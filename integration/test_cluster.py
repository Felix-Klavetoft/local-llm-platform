import json
import os
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http import HTTPStatus
from http.client import HTTPConnection
from typing import TYPE_CHECKING, NamedTuple
lazy from concurrent.futures import Future

import httpx2
import pytest
from pydantic import HttpUrl

from integration.argocd import Deploy, following
from integration.cluster import (
    CHART,
    CONTROLLER,
    FAKE_MODEL,
    GRAFANA,
    NAMESPACE,
    POSTGRES,
    PROMETHEUS,
    SCRIPT,
    START_SECONDS,
    SUPERVISOR_KEY,
    Cluster,
    start_command,
)
from integration.monitoring import (
    Alert,
    firing,
    panels_showing,
    queries_without_data,
    targets_read,
    wait_until,
)
from integration.parts import Finished, Key, run
from integration.test_release_controller import REQUEST
from local_llm_platform.gateway.model_server import ModelServer
from local_llm_platform.keys.quotas import BUSY_SECONDS
from local_llm_platform.releases.versions import read_pinned_versions
from tests import fake_model
from tests.test_gateway import error_code, events

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable, Iterator
    from pathlib import Path

DEFAULT_GRACE_SECONDS = 30
FIRST = read_pinned_versions().first
NEXT, *_ = sorted(read_pinned_versions().versions.keys() - {FIRST})
REQUIRED = ("--set=gateway.image=made-up:1", "--set=gateway.modelAddress=192.0.2.1")
LONGEST_CHAT_SECONDS = 120
CALLS_THAT_REACH_EVERY_GATEWAY = 20
REFUSE_CHANGES = """
CREATE FUNCTION refuse() RETURNS event_trigger LANGUAGE plpgsql
AS 'BEGIN RAISE EXCEPTION ''made-up failure''; END';
CREATE EVENT TRIGGER refuse_changes ON ddl_command_start EXECUTE FUNCTION refuse();
"""
ALLOW_CHANGES = "DROP EVENT TRIGGER refuse_changes; DROP FUNCTION refuse()"


@pytest.fixture(scope="module")
def name() -> str:
    own = f"local-llm-platform-test-{os.environ.get('CLUSTER_PORT', '8080')}"
    return os.environ.get("CLUSTER_NAME", own)


@pytest.fixture(scope="module")
def cluster(name: str) -> Iterator[Cluster]:
    cluster = Cluster(name)
    cluster.remove()
    try:
        cluster.kill_start(cluster.is_half_installed, "--set=gateway.replicas=0")
        cluster.must_start("--set=gateway.replicas=0")
        cluster.limit_memory("3g")
        cluster.add_fake_model()
        cluster.must_start()
        yield cluster
    finally:
        cluster.remove()


@pytest.fixture(scope="module")
def key(cluster: Cluster) -> Key:
    return cluster.new_key("payroll")


def test_remove_after_a_start_that_was_killed_halfway(name: str) -> None:
    cluster = Cluster(name)
    cluster.remove()
    neighbour = Cluster(f"{name}-{secrets.token_hex(4)}")
    with neighbour.made_by_somebody_else():
        cluster.kill_start(cluster.nodes)

        refused = cluster.start()
        assert refused.code == 1
        assert "scripts/cluster.sh remove" in refused.err
        assert cluster.nodes()

        cluster.remove()

        assert not cluster.nodes()
        assert len(neighbour.nodes()) == 1


@pytest.mark.parametrize("earlier", ["failed", "worked, and kind deleted it"])
def test_an_earlier_start_gives_no_right_to_a_later_cluster_of_that_name(
    name: str,
    earlier: str,
) -> None:
    cluster = Cluster(f"{name}-{secrets.token_hex(4)}")
    assert cluster.start(port="invalid").code == 1
    if earlier != "failed":
        cluster.kubeconfig.write_text("made-up login")

    with cluster.made_by_somebody_else():
        for command in ("remove", "start"):
            refused = cluster.tool(SCRIPT, command)
            assert refused.code == 1
            assert "This script did not make the cluster" in refused.err
        assert len(cluster.nodes()) == 1
    cluster.remove()


def test_the_chart_fits_the_schemas_of_kubernetes(cluster: Cluster) -> None:
    values = (*REQUIRED, "--set=nvidia.enabled=true")
    cluster.must("helm", "lint", "--strict", CHART, *values)
    rendered = cluster.must("helm", "template", CHART, *values)
    assert "nvidia.com/gpu" in rendered

    cluster.apply(rendered, "--dry-run=server", "--force-conflicts")

    misspelled = rendered.replace("livenessProbe:", "livenesProbe:")
    with pytest.raises(RuntimeError, match="livenesProbe"):
        cluster.apply(misspelled, "--dry-run=server", "--force-conflicts")


def test_the_nvidia_template_keeps_names_that_yaml_would_change(
    cluster: Cluster,
) -> None:
    rendered = cluster.must(
        *("helm", "template", CHART, *REQUIRED, "--set=nvidia.enabled=true"),
        "--set-string=nvidia.modelName=Qwen3: 4B #1",
        "--set-string=nvidia.modelVolumeClaim=20261227",
        "--show-only=templates/nvidia.yaml",
    )

    options = ("--dry-run=server", "--force-conflicts", "--output=json")
    pod = json.loads(cluster.apply(rendered, *options))["spec"]["template"]["spec"]
    assert "--served-model-name=Qwen3: 4B #1" in pod["containers"][0]["args"]
    assert pod["volumes"][0]["persistentVolumeClaim"]["claimName"] == "20261227"


@pytest.mark.parametrize(
    "url",
    [
        "http://model.example.com:8100",
        "http://model.example.com",
        "https://model.example.com",
        "https://10.0.0.7:65535/m/",
        "http://fake-model",
    ],
)
def test_prometheus_asks_the_model_where_the_gateway_does(
    cluster: Cluster,
    url: str,
) -> None:
    client = ModelServer(str(HttpUrl(url)), "made-up").client
    asked = client.build_request("GET", "/metrics").url
    port = asked.port or {"http": 80, "https": 443}[asked.scheme]

    rendered = cluster.must(
        *("helm", "template", CHART, "--set=gateway.image=made-up:1"),
        *("--set=gateway.modelAddress=10.0.0.7", f"--set=gateway.modelPort={port}"),
        f"--set-string=gateway.settings.GATEWAY_MODEL_URL={url}",
        "--show-only=templates/prometheus.yaml",
        "--show-only=templates/network.yaml",
    )
    options = ("--dry-run=server", "--force-conflicts", "--output=json")
    items = json.loads(cluster.apply(rendered, *options))["items"]
    found = {(item["kind"], item["metadata"]["name"]): item for item in items}

    config = found["ConfigMap", "prometheus"]["data"]["prometheus.yaml"]
    assert config.count(f"scheme: {asked.scheme}\n") == 2
    assert config.count(f'targets: ["{asked.host}:{port}"]\n') == 2
    assert f'metrics_path: "{asked.path}"\n' in config
    assert f'metrics_path: "{asked.path}/gpu"\n' in config
    to_model = {
        "to": [{"ipBlock": {"cidr": "10.0.0.7/32"}}],
        "ports": [{"port": port, "protocol": "TCP"}],
    }
    for name in ("gateway", "release-controller", "prometheus"):
        assert to_model in found["NetworkPolicy", name]["spec"]["egress"]


@pytest.mark.parametrize(
    "option",
    [
        "gateway.settings.GATEWAY_MODEL_KEY=made-up",
        "gateway.settings.GATEWAY_SUPERVISOR_KEY=made-up",
        "gateway.settings.GATEWAY_DATABASE_URL=made-up",
        "gateway.settings.GATEWAY_ROLE_PASSWORD=made-up",
        "gateway.settings.GATEWAY_MAX_SECONDS=2m",
        "gateway.settings.GATEWAY_MAX_SECONDS=090",
        "gateway.setings.GATEWAY_MODEL_NAME=made-up",
        "gateway.settings.GATEWAY_MODEL_URL=https://model.example.com:0443",
        "gateway.settings.GATEWAY_MODEL_URL=http://model.example.com:65536",
        "gateway.settings.GATEWAY_MODEL_URL=HTTP://model.example.com",
        "gateway.settings.GATEWAY_MODEL_URL=http://127.1",
        "gateway.settings.GATEWAY_MODEL_URL=http://[fd00::7]",
    ],
)
def test_the_chart_refuses_a_secret_and_a_misspelled_value(
    cluster: Cluster,
    option: str,
) -> None:
    values = (*REQUIRED, f"--set-string={option}")

    refused = cluster.tool("helm", "template", CHART, *values)

    assert "values don't meet the specifications of the schema" in refused.err


@pytest.mark.parametrize("url", ["http://made-up:8101", "http://192.0.2.2:8100"])
def test_the_chart_refuses_a_model_that_its_policies_do_not_open(
    cluster: Cluster,
    url: str,
) -> None:
    values = (*REQUIRED, f"--set-string=gateway.settings.GATEWAY_MODEL_URL={url}")

    assert "opens only" in cluster.tool("helm", "template", CHART, *values).err


def test_the_chart_refuses_a_request_whose_last_step_cannot_end(
    cluster: Cluster,
) -> None:
    request = REQUEST | {"last_step_seconds": REQUEST["longest_step_seconds"]}
    values = (*REQUIRED, f"--set-json=controller.requests.1={json.dumps(request)}")

    refused = cluster.tool("helm", "template", CHART, *values)

    assert "longest_step_seconds has to be longer" in refused.err


def test_a_new_model_key_restarts_the_pods_that_have_it(cluster: Cluster) -> None:
    def pods(version: str) -> dict[str, object]:
        option = f"--set-string=gateway.modelKeyVersion={version}"
        rendered = cluster.must("helm", "template", CHART, *REQUIRED, option)
        options = ("--dry-run=server", "--force-conflicts", "--output=json")
        items = json.loads(cluster.apply(rendered, *options))["items"]
        return {
            item["metadata"]["name"]: item["spec"]["template"]
            for item in items
            if item["kind"] == "Deployment"
        }

    before, after = pods("1"), pods("2")

    assert {name for name in after if after[name] != before[name]} == {
        "gateway",
        "prometheus",
        "release-controller",
    }


def test_every_pod_runs_without_root_and_within_limits(
    cluster: Cluster,
    key: Key,
) -> None:
    assert len(cluster.ready_gateways()) == 2
    answer = cluster.chat(key, "one two")
    assert answer.status_code == 200
    assert cluster.query("SELECT status FROM usage ORDER BY admitted_at DESC") == [
        "complete",
    ]

    for pod in cluster.platform_pods():
        assert cluster.kubectl("exec", pod, "--", "id", "-u").strip() != "0"
        written = cluster.tool(
            "kubectl",
            f"--namespace={NAMESPACE}",
            "exec",
            pod,
            "--",
            "touch",
            "/made-up",
        )
        assert "Read-only file system" in written.err
        spec = cluster.read("pod", pod)["spec"]
        for container in spec["containers"] + spec.get("initContainers", []):
            assert set(container["resources"]["limits"]) == {"cpu", "memory"}


def test_a_client_that_waits_as_told_can_send_again_on_its_connection(
    cluster: Cluster,
) -> None:
    connection = HTTPConnection("127.0.0.1", int(cluster.port), timeout=10)
    for seconds in (0, BUSY_SECONDS + 0.5):
        time.sleep(seconds)
        connection.request("GET", "/healthz")
        answer = connection.getresponse()
        answer.read()
        assert answer.status == HTTPStatus.OK
    connection.close()


def test_each_pod_reaches_only_what_it_needs(cluster: Cluster) -> None:
    gateway, other = cluster.ready_gateways()
    places = {
        "gateway": (cluster.address_of(other), 8000),
        "metrics": (cluster.address_of(other), 9100),
        "orders": (cluster.address_of(other), 9101),
        "model": (cluster.address(FAKE_MODEL), 8001),
        "database": (cluster.address(POSTGRES), 5432),
        "prometheus": (cluster.address(PROMETHEUS), 9090),
        "releases": (cluster.address(CONTROLLER), 9102),
        "grafana": (cluster.address(GRAFANA), 3000),
        "internet": ("1.1.1.1", 443),
    }

    def reached_from(name: str, pod: str) -> set[str]:
        with ThreadPoolExecutor() as threads:
            answers = {
                place: threads.submit(cluster.reaches_without_python, pod, *address)
                for place, address in places.items()
                if place != name
            }
        return {place for place, answer in answers.items() if answer.result()}

    def wait_until_reached(expected: set[str], pod: str, namespace: str) -> None:
        deadline = time.monotonic() + START_SECONDS
        while (found := cluster.reached_by(pod, namespace, places)) != expected:
            assert time.monotonic() < deadline, found

    assert cluster.reached_by(gateway, NAMESPACE, places) == {"model", "database"}
    release_controller = "deployment/release-controller"
    controller = cluster.reached_by(release_controller, NAMESPACE, places)
    assert controller == {"model", "database", "prometheus", "releases"}
    prometheus = reached_from("prometheus", "deployment/prometheus")
    assert prometheus == {"metrics", "model", "releases"}
    assert reached_from("grafana", "deployment/grafana") == {"prometheus"}
    assert reached_from("database", "postgres-0") == set()
    for namespace in (NAMESPACE, "default"):
        with cluster.stranger(namespace):
            wait_until_reached(set(), "pod/stranger", namespace)
            with cluster.stranger_may_send(namespace):
                open_to_all = {"internet", "gateway", "orders"}
                wait_until_reached(open_to_all, "pod/stranger", namespace)


class Upgrade(NamedTuple):
    before: set[str]
    after: set[str]
    statuses: list[int]
    seconds: float
    second_start: Finished
    held: httpx2.Response
    endless: Future[tuple[httpx2.Response, float]]


@pytest.fixture(scope="module")
def upgrade(cluster: Cluster) -> Iterator[Upgrade]:
    key = cluster.new_key("upgrade")

    def ask_without_end() -> tuple[httpx2.Response, float]:
        asked_at = time.monotonic()
        answer = cluster.chat(key, "stall this", stream=True)
        return answer, time.monotonic() - asked_at

    before = cluster.ready_gateways()
    changes = {"GATEWAY_MAX_ANSWER_TOKENS": "900"}
    cluster.query("DROP INDEX usage_of_team")
    with ThreadPoolExecutor() as threads:
        asked_at = time.monotonic()
        held = threads.submit(cluster.chat, key, "hold this", stream=True)
        endless = threads.submit(ask_without_end)
        while cluster.open_calls() < 2:
            assert time.monotonic() - asked_at < DEFAULT_GRACE_SECONDS
        with cluster.traffic(key) as statuses:
            first = threads.submit(cluster.start, **changes)
            cluster.wait_for_pending_release()
            second = threads.submit(cluster.start, port="", **changes)
            assert first.result().code == 0
        seconds = time.monotonic() - asked_at
        after = cluster.ready_gateways()
        assert cluster.open_calls() == 2
        cluster.call_fake_model("POST", "/release")
        yield Upgrade(
            before,
            after,
            statuses,
            seconds,
            second.result(),
            held.result(),
            endless,
        )


def test_an_upgrade_prepares_the_database_and_refuses_no_request(
    cluster: Cluster,
    upgrade: Upgrade,
) -> None:
    assert len(upgrade.after) == 2
    assert upgrade.after.isdisjoint(upgrade.before)
    assert cluster.query("SELECT to_regclass('usage_of_team')") == ["usage_of_team"]
    assert set(upgrade.statuses) == {200}


def test_a_start_waits_for_the_one_that_is_running(
    cluster: Cluster,
    upgrade: Upgrade,
) -> None:
    assert "unfollow or remove is running" in upgrade.second_start.err
    assert upgrade.second_start.code == 0
    address = f"http://127.0.0.1:{cluster.port}"
    assert upgrade.second_start.out.endswith(f"ready on {address}\n")


def test_a_start_refuses_another_port_than_the_cluster_has(cluster: Cluster) -> None:
    refused = cluster.start(port="1")

    assert refused.code == 1
    assert f"listens on 127.0.0.1:{cluster.port}" in refused.err


def test_a_start_that_helm_refuses_does_not_blame_the_gateways(
    cluster: Cluster,
) -> None:
    refused = cluster.start(GATEWAY_MAX_SECONDS="090")

    assert refused.code == 1
    assert "GATEWAY_MAX_SECONDS" in refused.err
    assert "The platform did not start" in refused.err
    assert "A gateway is not ready" not in refused.err


def test_a_start_after_one_that_was_killed_during_an_upgrade(
    cluster: Cluster,
    key: Key,
) -> None:
    before = cluster.ready_gateways()
    unreachable = {"GATEWAY_MODEL_URL": "http://nowhere:8001"}
    cluster.kill_start(lambda: len(cluster.gateways()) == 3, **unreachable)
    assert cluster.pending_releases()

    recovered = cluster.start(GATEWAY_MAX_ANSWER_TOKENS="900")

    assert recovered.code == 0, recovered.err
    assert not cluster.pending_releases()
    assert cluster.ready_gateways() == before
    assert cluster.chat(key, "one two").status_code == 200


@pytest.mark.parametrize("cause", ["prepare fails", "the model address is wrong"])
def test_an_upgrade_that_cannot_work_leaves_the_old_gateways_in_traffic(
    cluster: Cluster,
    key: Key,
    cause: str,
) -> None:
    before = cluster.ready_gateways()
    is_prepare = cause == "prepare fails"
    longest_answer = "800" if is_prepare else "700"
    changes = {"GATEWAY_MAX_ANSWER_TOKENS": longest_answer}
    if is_prepare:
        cluster.query(REFUSE_CHANGES)
    else:
        changes["GATEWAY_MODEL_URL"] = "http://nowhere:8001"
    try:
        with cluster.traffic(key) as statuses:
            failed = cluster.start("--timeout=20s", **changes)
        gateways = cluster.gateways()
    finally:
        if is_prepare:
            cluster.query(ALLOW_CHANGES)

    assert failed.code == 1
    assert "A gateway is not ready" in failed.err
    assert set(statuses) == {200}
    assert {pod.name for pod in gateways if pod.is_ready} == before
    [new] = [pod for pod in gateways if pod.name not in before]
    assert bool(new.failures_to_prepare) == is_prepare
    assert bool(new.container_id) != is_prepare
    assert cluster.chat(key, "one two").status_code == 200

    cluster.must_start(GATEWAY_MAX_ANSWER_TOKENS=longest_answer)
    assert cluster.ready_gateways().isdisjoint(before)


def test_an_upgrade_lets_the_longest_chat_end(
    cluster: Cluster,
    upgrade: Upgrade,
) -> None:
    assert upgrade.seconds < LONGEST_CHAT_SECONDS - 2 * DEFAULT_GRACE_SECONDS
    assert events(upgrade.held)[-1] == "[DONE]"

    answer, seconds = upgrade.endless.result()

    assert '"model_timeout"' in events(answer)[-1]
    assert seconds >= LONGEST_CHAT_SECONDS
    assert cluster.query(
        "SELECT status FROM usage WHERE team = 'upgrade' ORDER BY status",
    ) == ["complete", "timed_out"]
    assert cluster.query("SELECT id FROM slots") == []


def test_only_a_frozen_gateway_restarts_while_the_database_and_model_are_down(
    cluster: Cluster,
    key: Key,
) -> None:
    frozen, other = cluster.gateways()
    cluster.scale("deployment/fake-model", 0)
    cluster.scale("statefulset/postgres", 0)
    cluster.kubectl("wait", "--for=delete", "pod/postgres-0", "--timeout=90s")
    cluster.freeze(frozen)

    cluster.wait_for_gateway(frozen.name, restarts=1, is_ready=False)
    cluster.wait_for_gateway(other.name, restarts=0, is_ready=True)
    refused = cluster.get(key)
    assert (refused.status_code, error_code(refused)) == (503, "keys_unavailable")

    cluster.scale("statefulset/postgres", 1)
    cluster.wait_until_keys_work(key)
    failed = cluster.chat(key, "one two")
    assert (failed.status_code, error_code(failed)) == (502, "model_unavailable")

    cluster.scale("deployment/fake-model", 1)
    cluster.wait_for_gateway(frozen.name, restarts=1, is_ready=True)
    assert cluster.chat(key, "one two").status_code == 200


def every_gateway_answers(ask: Callable[[], httpx2.Response]) -> bool:
    try:
        return all(
            ask().status_code == HTTPStatus.OK
            for _ in range(CALLS_THAT_REACH_EVERY_GATEWAY)
        )
    except httpx2.TransportError:
        return False


def test_the_supervisor_gets_orders_and_users_wait_until_the_first_version_answers(
    cluster: Cluster,
    key: Key,
) -> None:
    ask_for_orders = partial(cluster.ask_for_orders, SUPERVISOR_KEY)
    before = cluster.ready_gateways()
    cluster.call_fake_model("PUT", f"/stopped-version/{FIRST}")
    cluster.kubectl("delete", "pod", *before)

    wait_until(partial(every_gateway_answers, ask_for_orders))
    assert cluster.ready_gateways() == set()
    assert ask_for_orders().json() == {"active": FIRST, "candidate": None}
    for wrong in (key.text, fake_model.KEY):
        assert cluster.ask_for_orders(wrong).status_code == HTTPStatus.UNAUTHORIZED
    with pytest.raises(httpx2.TransportError):
        cluster.get(key)

    cluster.call_fake_model("DELETE", "/calls")
    wait_until(lambda: len(cluster.ready_gateways()) == len(before))
    wait_until(partial(every_gateway_answers, partial(cluster.get, key)))
    assert cluster.chat(key, "one two").status_code == HTTPStatus.OK


def test_a_replayed_release_is_stopped_with_an_alert_or_goes_to_100_percent(
    cluster: Cluster,
) -> None:
    replay = (sys.executable, "scripts/replay.py", NEXT, *start_command()[2:])
    stopped = Alert("ReleaseStopped")

    cluster.call_fake_model("PUT", f"/behaviors/{NEXT}/failing")
    bad = cluster.tool(*replay)
    assert (bad.code, "with 10% of the chats" in bad.out) == (1, True), bad
    assert f"{NEXT}: stopped, failed" in bad.out
    wait_until(lambda: stopped in firing(cluster))

    cluster.call_fake_model("DELETE", "/calls")
    good = cluster.tool(*replay)
    assert (good.code, "with 100% of the chats" in good.out) == (0, True), good
    assert " whole answers and 0 errors" in good.out
    assert cluster.ask_for_orders(SUPERVISOR_KEY).json() == {
        "active": NEXT,
        "candidate": None,
    }
    wait_until(lambda: stopped not in firing(cluster))


def test_an_alert_goes_off_while_the_model_is_down_and_clears(
    cluster: Cluster,
) -> None:
    about_the_model = {
        Alert("ModelDown"),
        Alert("MeasurementMissing", "GPU of the Mac"),
    }
    gateways = [("gateway", f"{ip}:9100") for ip in cluster.addresses("gateway")]
    model = [("gpu", "fake-model:8001"), ("model", "fake-model:8001")]
    controller = [("release-controller", "release-controller:9102")]
    platform = gateways + controller
    assert len(gateways) == 2
    wait_until(lambda: targets_read(cluster) == sorted(platform + model))
    wait_until(lambda: not firing(cluster) & about_the_model)

    cluster.scale("deployment/fake-model", 0)
    wait_until(lambda: targets_read(cluster) == sorted(platform))
    for metric in ("mac_gpu_busy_seconds", "vllm:"):
        assert panels_showing(cluster, metric) == []
    wait_until(lambda: about_the_model <= firing(cluster))

    cluster.scale("deployment/fake-model", 1)
    wait_until(lambda: not firing(cluster) & about_the_model)


@pytest.mark.parametrize(
    "origin",
    ["https://made-up.example", "null", "http://127.0.0.1:9090"],
)
def test_prometheus_lets_no_other_site_read_its_answers(
    cluster: Cluster,
    origin: str,
) -> None:
    answer = cluster.tool(
        *("kubectl", f"--namespace={NAMESPACE}", "exec", "deployment/prometheus"),
        *("--", "wget", "-S", "-O", "/dev/null", f"--header=Origin: {origin}"),
        "http://127.0.0.1:9090/api/v1/status/config",
    )

    assert "HTTP/1.1 200 OK" in answer.err
    assert "Access-Control-Allow-Origin" not in answer.err


def test_every_query_on_the_dashboard_gives_data(cluster: Cluster, key: Key) -> None:
    def is_complete() -> bool:
        cluster.chat(key, "one two", stream=True)
        return not queries_without_data(cluster)

    try:
        wait_until(is_complete)
    except TimeoutError:
        assert queries_without_data(cluster) == []


class Followed(NamedTuple):
    deploy: Deploy
    process: subprocess.Popen[bytes]
    github_calls: Path


@pytest.fixture(scope="module")
def followed(
    cluster: Cluster,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Followed]:
    folder = tmp_path_factory.mktemp("follow")
    deploy = Deploy(cluster)
    with following(cluster, folder) as process:
        deploy.serve()
        revision = deploy.merge()
        deploy.follow_it()
        deploy.wait_for(revision)
        yield Followed(deploy, process, folder / "calls")


def database_and_secrets(cluster: Cluster) -> list[str]:
    template = (
        "{{range .items}}{{.metadata.uid}} {{.metadata.generation}} {{.data}}\n{{end}}"
    )
    output = f"--output=go-template={template}"
    kept = (
        "postgres-password",
        "gateway-password",
        "controller-password",
        "model-key",
        "supervisor-key",
    )
    return cluster.kubectl(
        *("get", "pod/postgres-0", "persistentvolumeclaim/data-postgres-0"),
        *("statefulset/postgres", *(f"secret/{name}" for name in kept), output),
    ).splitlines()


def test_a_merge_reaches_the_cluster_and_touches_no_data(
    cluster: Cluster,
    key: Key,
    followed: Followed,
) -> None:
    before = cluster.ready_gateways()
    kept = database_and_secrets(cluster)
    orders = cluster.ask_for_orders(SUPERVISOR_KEY).json()

    with cluster.traffic(key) as statuses:
        settings = {"GATEWAY_MAX_CONTEXT_TOKENS": "2000"}
        followed.deploy.wait_for(followed.deploy.merge(gateway={"settings": settings}))

    assert set(statuses) == {200}
    assert len(cluster.ready_gateways()) == 2
    assert cluster.ready_gateways().isdisjoint(before)
    assert database_and_secrets(cluster) == kept
    assert cluster.ask_for_orders(SUPERVISOR_KEY).json() == orders


@pytest.mark.parametrize(
    ("changes", "seen"),
    [
        ({"gateway": {"made_up": 1}}, "made_up"),
        ({"gateway": {"image": "localhost/made-up:1"}}, "Progressing"),
        ({"postgres": {"storage": "2Gi"}}, "statefulsets"),
    ],
    ids=["does not render", "has no image", "changes the database"],
)
def test_a_bad_merge_leaves_the_platform_in_traffic(
    cluster: Cluster,
    key: Key,
    followed: Followed,
    changes: dict[str, dict[str, object]],
    seen: str,
) -> None:
    before = cluster.ready_gateways()
    kept = database_and_secrets(cluster)

    with cluster.traffic(key) as statuses:
        followed.deploy.merge(**changes)
        wait_until(lambda: seen in json.dumps(followed.deploy.status()))

    assert set(statuses) == {200}
    assert cluster.ready_gateways() == before
    assert database_and_secrets(cluster) == kept

    followed.deploy.wait_for(followed.deploy.merge())


def test_unfollow_gives_the_platform_back_to_start(
    cluster: Cluster,
    key: Key,
    followed: Followed,
) -> None:
    refused = cluster.start()
    assert refused.code == 1
    assert "scripts/cluster.sh unfollow" in refused.err
    settings = {"GATEWAY_MAX_BODY_BYTES": "1000"}
    followed.deploy.wait_for(followed.deploy.merge(gateway={"settings": settings}))
    before = cluster.ready_gateways()

    cluster.must(SCRIPT, "unfollow")

    assert followed.process.wait(START_SECONDS) == 0
    assert "--method DELETE" in followed.github_calls.read_text().splitlines()[-1]
    assert cluster.tool("kubectl", "get", "namespace", "argocd").code == 1
    assert cluster.ready_gateways() == before

    cluster.must_start()
    assert cluster.chat(key, "one two").status_code == 200
    gateway = json.dumps(cluster.read("deployment", "gateway"))
    assert "GATEWAY_MAX_BODY_BYTES" not in gateway


def test_no_log_and_no_release_has_a_secret(cluster: Cluster, key: Key) -> None:
    passwords = [
        cluster.kubectl(
            "get",
            "secret",
            f"{role}-password",
            "--output=go-template={{.data.POSTGRES_PASSWORD | base64decode}}",
        )
        for role in ("postgres", "gateway", "controller")
    ]
    assert [len(password) for password in passwords] == [64, 64, 64]
    seen = [
        cluster.must("helm", "get", "all", "platform", f"--namespace={NAMESPACE}"),
        cluster.kubectl("get", "events,pods,deployments,statefulsets", "--output=json"),
        *(
            cluster.kubectl("logs", pod, "--all-containers")
            for pod in [
                *cluster.ready_gateways(),
                "postgres-0",
                "deployment/release-controller",
                "deployment/prometheus",
                "deployment/grafana",
            ]
        ),
    ]

    assert all("Uvicorn running" in log for log in seen[2:4])
    for secret in [*passwords, fake_model.KEY, SUPERVISOR_KEY, *key.traces]:
        assert not [text for text in seen if secret in text]


def test_remove_leaves_nothing_of_the_cluster(cluster: Cluster) -> None:
    assert run("kind", "get", "clusters").out.split().count(cluster.name) == 1

    cluster.remove()

    assert cluster.name not in run("kind", "get", "clusters").out.split()
    images = cluster.must(cluster.engine, "images", "--format={{.Repository}}")
    assert f"{cluster.name}-gateway" not in images
    assert not cluster.kubeconfig.exists()
