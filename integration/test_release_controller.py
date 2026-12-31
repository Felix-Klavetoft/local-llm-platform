import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from itertools import cycle, islice
from typing import TYPE_CHECKING, Any, NamedTuple
lazy from collections.abc import Callable, Iterator

import httpx2
import pytest

from integration.monitoring import PROMETHEUS_IMAGE
from integration.parts import Database, Launch, free_port, podman
from integration.test_concurrency import messages
from integration.test_quotas import VERSION as FIRST
from local_llm_platform.releases.versions import read_pinned_versions
from tests import fake_model
from tests.test_gateway import ask, events

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from integration.parts import Gateway

type Stage = tuple[str, int]

NEXT, *_ = sorted(read_pinned_versions().versions.keys() - {FIRST})
LONGEST_WAIT_SECONDS = 60
CLIENTS = 8
STEPS: list[Stage] = [
    ("steady", 0),
    ("starting", 0),
    ("testing", 0),
    ("shifting", 10),
    ("shifting", 50),
    ("shifting", 100),
]
REQUEST: dict[str, Any] = {
    "version": NEXT,
    "failed": {"most_percent": 2, "most_above_others_percent": 2},
    "first_text": {
        "after_seconds": 1,
        "most_percent": 5,
        "most_above_others_percent": 5,
    },
    "total": {"after_seconds": 1, "most_percent": 5, "most_above_others_percent": 5},
    "chats_per_step": 100,
    "step_seconds": 2,
    "last_step_seconds": 2,
    "longest_step_seconds": 45,
    "start_seconds": 20,
    "missing_seconds": 8,
}
SHOW_RELEASE = (
    "SELECT active_version, candidate_version, previous_version, owner "
    "FROM release WHERE owner >= $1"
)
SHOW_STAGE = (
    "SELECT phase, candidate_share FROM release, release_requests "
    "WHERE number = $1 AND result IS NULL"
)
SHOW_RESULT = "SELECT result, reason FROM release_requests WHERE number = $1"
SHOW_CHATS = (
    "SELECT status, count(*)::integer FROM usage "
    "WHERE team = $1 AND version = $2 GROUP BY status"
)
FORGET_REQUESTS = "TRUNCATE release_requests"
BACK_TO_FIRST = (
    "UPDATE release SET written_by = owner + 1, phase = 'steady', active_version = $1, "
    "candidate_version = NULL, candidate_share = 0, previous_version = NULL "
    "RETURNING owner"
)
BREAK_CONNECTIONS = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1"
)
MORE_CHATS = (
    "UPDATE release SET written_by = owner + 1, candidate_share = 50 RETURNING owner"
)


class Platform(NamedTuple):
    database: Database
    gateways: list[Gateway]
    model: httpx2.Client
    model_url: str
    prometheus: str
    prometheus_url: str
    folder: Path

    @contextmanager
    def controller(self, *requests: dict[str, Any]) -> Generator[Controller]:
        port = free_port()
        file = self.folder / f"requests-{port}.json"
        file.write_text(json.dumps(dict(enumerate(requests, 1))))
        log = self.folder / f"controller-{port}.log"
        variables = {
            "GATEWAY_MODEL_URL": self.model_url,
            "GATEWAY_MODEL_KEY": fake_model.KEY,
            "GATEWAY_MODEL_NAME": fake_model.MODEL,
            "GATEWAY_DATABASE_URL": self.database.controller_url,
            "CONTROLLER_PROMETHEUS_URL": self.prometheus_url,
            "CONTROLLER_REQUESTS": str(file),
            "CONTROLLER_METRICS_PORT": str(port),
            "CONTROLLER_POLL_SECONDS": "0.3",
        }
        with (
            log.open("w") as output,
            subprocess.Popen(
                [sys.executable, "-m", "local_llm_platform.controller"],
                env=os.environ | variables,
                stdout=output,
                stderr=output,
            ) as process,
        ):
            try:
                yield Controller(process, f"http://127.0.0.1:{port}/metrics", log)
            finally:
                process.kill()

    def stage(self, number: int = 1) -> Stage | None:
        found = self.database.query(SHOW_STAGE, number)
        return tuple(found[0]) if found else None

    def result(self, number: int = 1) -> tuple[str | None, str | None] | None:
        found = self.database.query(SHOW_RESULT, number)
        return tuple(found[0]) if found else None

    def wait_for_stage(self, stage: Stage) -> None:
        wait_until(lambda: self.stage() == stage)

    def wait_for_end(self, number: int = 1) -> tuple[str | None, str | None]:
        wait_until(lambda: (self.result(number) or (None,))[0])
        return self.result(number) or (None, None)

    def release(self) -> tuple[Any, ...]:
        return tuple(self.database.query(SHOW_RELEASE, 0)[0])

    def chats(self, team: str, version: str) -> dict[str, int]:
        return dict(map(tuple, self.database.query(SHOW_CHATS, team, version)))

    @contextmanager
    def traffic(self, team: str) -> Generator[Callable[[str], str]]:
        key = self.database.new_team(team)
        headers = {"Authorization": f"Bearer {key.text}"}
        is_over = False

        def chat(gateway: Gateway, content: str) -> str:
            answer = gateway.client.post(
                "/v1/chat/completions",
                json=ask(content, stream=True),
                headers=headers,
            )
            return events(answer)[-1] if answer.is_success else answer.text

        def go_on(gateway: Gateway) -> None:
            while not is_over:
                chat(gateway, "one two")

        with ThreadPoolExecutor(CLIENTS) as threads:
            going = [
                threads.submit(go_on, gateway)
                for gateway in islice(cycle(self.gateways), CLIENTS)
            ]
            try:
                yield lambda content: chat(self.gateways[0], content)
            finally:
                is_over = True
            for each in going:
                each.result()


class Controller(NamedTuple):
    process: subprocess.Popen[bytes]
    metrics_url: str
    log: Path

    @property
    def owns(self) -> bool:
        return "owns the releases" in self.log.read_text()

    def metrics(self) -> list[str]:
        answer = httpx2.get(self.metrics_url, trust_env=False)
        return answer.text.splitlines()


def wait_until(is_so: Callable[[], object]) -> None:
    deadline = time.monotonic() + LONGEST_WAIT_SECONDS
    while not is_so():
        if time.monotonic() > deadline:
            raise TimeoutError
        time.sleep(0.05)


@pytest.fixture(scope="module")
def running(
    database: Database,
    launch: Launch,
    model_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Platform]:
    folder = tmp_path_factory.mktemp("releases")
    port = free_port()
    name = f"{database.container}-prometheus"
    with ExitStack() as stack:
        gateways = [stack.enter_context(launch(f"release-{each}")) for each in "ab"]
        config = {
            "global": {"scrape_interval": "1s", "scrape_timeout": "1s"},
            "scrape_configs": [
                {
                    "job_name": "gateway",
                    "static_configs": [
                        {
                            "targets": [
                                each.metrics_url.split("/")[2] for each in gateways
                            ],
                        },
                    ],
                },
            ],
        }
        file = folder / "prometheus.yaml"
        file.write_text(json.dumps(config))
        file.chmod(0o644)
        podman(
            "run",
            "--detach",
            "--network=host",
            f"--name={name}",
            f"--volume={file}:/etc/prometheus/prometheus.yaml:ro",
            PROMETHEUS_IMAGE,
            "--config.file=/etc/prometheus/prometheus.yaml",
            f"--web.listen-address=127.0.0.1:{port}",
        )
        stack.callback(podman, "rm", "--force", "--volumes", name)
        with httpx2.Client(base_url=model_url, trust_env=False) as model:
            yield Platform(
                database,
                gateways,
                model,
                model_url,
                name,
                f"http://127.0.0.1:{port}",
                folder,
            )


@pytest.fixture
def platform(running: Platform) -> Iterator[Platform]:
    running.model.delete("/calls")
    running.database.query(BACK_TO_FIRST, FIRST)
    running.database.query(FORGET_REQUESTS)
    yield running
    running.model.post("/release")
    running.model.delete("/calls")
    running.database.query(BACK_TO_FIRST, FIRST)


def test_a_good_version_is_released_although_its_controller_is_killed_in_each_step(
    platform: Platform,
) -> None:
    *_, owner = platform.release()
    with ExitStack() as controllers, platform.traffic("good"):
        owning = controllers.enter_context(platform.controller(REQUEST))
        wait_until(lambda: owning.owns)
        standby = controllers.enter_context(platform.controller(REQUEST))
        for stage in STEPS:
            platform.wait_for_stage(stage)
            assert not standby.owns
            owning.process.kill()
            owning = standby
            wait_until(lambda running=owning: running.owns)
            standby = controllers.enter_context(platform.controller(REQUEST))

        assert platform.wait_for_end() == ("released", None)

    assert platform.release() == (NEXT, None, FIRST, owner + 1 + len(STEPS))
    for version in (FIRST, NEXT):
        assert platform.chats("good", version).keys() == {"complete"}


@pytest.mark.parametrize(
    ("behavior", "reason", "last_step", "right_answers"),
    [
        ("wrong", "wrong_answers", ("testing", 0), 0),
        ("slow", "slow_first_text", ("shifting", 10), 50),
        ("failing", "failed", ("shifting", 10), 50),
    ],
)
def test_a_bad_version_is_stopped_and_never_tried_again(
    platform: Platform,
    behavior: str,
    reason: str,
    last_step: Stage,
    right_answers: int,
) -> None:
    platform.model.put(f"/behaviors/{NEXT}/{behavior}")
    seen: list[Stage | None] = []
    with (
        platform.controller(REQUEST) as controller,
        platform.traffic(behavior) as chat,
    ):

        def has_ended() -> bool:
            seen.append(platform.stage())
            return (platform.result() or (None,))[0] is not None

        wait_until(has_ended)
        before = platform.chats(behavior, NEXT)
        assert chat("one two") == "[DONE]"
        time.sleep(2)
        metrics = controller.metrics()

    assert platform.result() == ("stopped", reason)
    assert [stage for stage in dict.fromkeys(seen) if stage][-1] == last_step
    assert platform.release()[:3] == (FIRST, None, None)
    assert bool(before) == (last_step[0] == "shifting")
    assert platform.chats(behavior, FIRST).keys() == {"complete"}
    stopped = f'llm_release_stopped{{reason="{reason}",version="{NEXT}"}} 1.0'
    assert stopped in metrics
    assert f'llm_release_share_percent{{version="{FIRST}"}} 100.0' in metrics
    right = f'llm_release_right_answers{{version="{NEXT}"}} {right_answers}.0'
    assert right in metrics


def test_a_version_that_does_not_start_in_time_is_stopped(platform: Platform) -> None:
    platform.model.put(f"/stopped-version/{NEXT}")
    with (
        platform.controller(REQUEST | {"start_seconds": 3}),
        platform.traffic("not-ready") as chat,
    ):
        assert platform.wait_for_end() == ("stopped", "not_ready")
        assert chat("one two") == "[DONE]"
    assert platform.release()[:3] == (FIRST, None, None)
    assert platform.chats("not-ready", FIRST).keys() == {"complete"}
    assert platform.chats("not-ready", NEXT) == {}


@pytest.mark.parametrize("change", ["behaviors/{}/failing", "stopped-version/{}"])
def test_a_version_that_breaks_at_100_percent_and_ignores_a_stop_is_rolled_back(
    platform: Platform,
    change: str,
) -> None:
    longer = REQUEST | {"last_step_seconds": 35, "missing_seconds": 30}
    with (
        ThreadPoolExecutor() as threads,
        platform.controller(longer),
        platform.traffic("rolled-back") as chat,
    ):
        platform.wait_for_stage(("shifting", 100))
        lingering = threads.submit(chat, "linger")
        wait_until(lambda: "linger" in messages(platform.model))
        platform.model.put(f"/{change.format(NEXT)}")

        assert platform.wait_for_end() == ("stopped", "failed")
        assert platform.release()[:3] == (FIRST, None, None)
        assert chat("one two") == "[DONE]"
        wait_until(lambda: platform.chats("rolled-back", NEXT).get("running") == 1)
        assert not lingering.done()
        platform.model.post("/release")


@pytest.mark.parametrize("missing", ["measurements", "previous version", "chats"])
def test_a_release_without_what_it_is_judged_by_is_stopped(
    platform: Platform,
    missing: str,
) -> None:
    if missing == "chats":
        with platform.controller(REQUEST | {"longest_step_seconds": 12}):
            assert platform.wait_for_end() == ("stopped", "too_few_chats")
        return
    shorter = REQUEST | {"longest_step_seconds": 25}
    with platform.controller(shorter), platform.traffic(missing.replace(" ", "-")):
        if missing == "measurements":
            platform.wait_for_stage(("shifting", 10))
            podman("pause", platform.prometheus)
        else:
            platform.wait_for_stage(("shifting", 100))
            platform.model.put(f"/stopped-version/{FIRST}")
        try:
            assert platform.wait_for_end() == ("stopped", "measurements_missing")
        finally:
            if missing == "measurements":
                podman("unpause", platform.prometheus)
    assert platform.release()[:3] == (FIRST, None, None)


def test_a_request_that_is_merged_during_a_release_waits_for_its_end(
    platform: Platform,
) -> None:
    changed = REQUEST | {"version": FIRST}
    with platform.traffic("merge"):
        with platform.controller(REQUEST):
            platform.wait_for_stage(("shifting", 10))
        with platform.controller(changed, REQUEST | {"version": NEXT}):
            while platform.result() == (None, None):
                assert platform.result(2) is None
            assert platform.result() == ("released", None)
            assert platform.wait_for_end(2) == ("stopped", "request_not_possible")
    assert platform.release()[0] == NEXT


def test_missing_measurements_end_a_release_although_its_controller_starts_again(
    platform: Platform,
) -> None:
    with platform.traffic("starts-again"):
        with platform.controller(REQUEST):
            platform.wait_for_stage(("shifting", 10))
        podman("pause", platform.prometheus)
        try:
            for _ in range(3):
                with platform.controller(REQUEST) as controller:
                    wait_until(lambda running=controller: running.owns)
                    time.sleep(REQUEST["missing_seconds"] - 1)
            assert platform.result() == ("stopped", "measurements_missing")
        finally:
            podman("unpause", platform.prometheus)


def test_no_release_metric_is_shown_while_the_database_is_silent(
    platform: Platform,
) -> None:
    platform.model.put(f"/behaviors/{NEXT}/silent")

    def shown(controller: Controller) -> list[str]:
        return [each for each in controller.metrics() if each.startswith("llm_release")]

    with platform.controller(REQUEST) as controller:
        with platform.traffic("silent"):
            platform.wait_for_stage(("testing", 0))
        share = f'llm_release_share_percent{{version="{FIRST}"}} 100.0'
        wait_until(lambda: share in shown(controller))
        platform.database.tell("pause")
        try:
            wait_until(lambda: not shown(controller))
            assert "starting again after" in controller.log.read_text()
        finally:
            platform.database.tell("unpause")
        wait_until(lambda: share in shown(controller))


def test_a_request_whose_number_another_one_has_used_is_named_once_in_the_log(
    platform: Platform,
) -> None:
    used = REQUEST | {"version": FIRST}
    with platform.controller(used):
        assert platform.wait_for_end() == ("stopped", "request_not_possible")
    said = (
        f"release controller: request 1 in git, for {NEXT}, never starts, because "
        "another request has used its number. Give it a new number\n"
    )

    def log_after_a_new_connection(controller: Controller) -> str:
        wait_until(lambda: controller.owns)
        platform.database.query(BREAK_CONNECTIONS, "controller")
        wait_until(lambda: controller.log.read_text().count("owns the releases") == 2)
        time.sleep(1)
        return controller.log.read_text()

    with platform.controller(REQUEST) as controller:
        assert log_after_a_new_connection(controller).count(said) == 1
    with platform.controller(used) as controller:
        assert "never starts" not in log_after_a_new_connection(controller)


def test_a_stopped_release_is_shown_until_the_next_one_ends(platform: Platform) -> None:
    impossible = REQUEST | {"version": FIRST}
    with platform.controller(impossible, REQUEST) as controller:
        wait_until(lambda: platform.stage(2) == STEPS[0])
        time.sleep(1)
        reason = "request_not_possible"
        stopped = f'llm_release_stopped{{reason="{reason}",version="{FIRST}"}} 1.0'
        assert stopped in controller.metrics()


@pytest.mark.parametrize(
    ("change", "values"),
    [(BACK_TO_FIRST, [FIRST]), (MORE_CHATS, [])],
    ids=["taken away", "more chats"],
)
def test_a_candidate_that_is_changed_by_hand_ends_the_release(
    platform: Platform,
    change: str,
    values: list[str],
) -> None:
    with platform.controller(REQUEST), platform.traffic("by-hand"):
        platform.wait_for_stage(("shifting", 10))
        platform.database.query(change, *values)
        assert platform.wait_for_end() == ("stopped", "changed_by_hand")
    assert platform.release()[:3] == (FIRST, None, None)


def test_an_empty_cluster_starts_with_the_first_version_and_skips_old_requests(
    platform: Platform,
) -> None:
    platform.database.query("DROP TABLE release, release_requests")
    platform.database.wait_until_prepared()

    with platform.controller(REQUEST) as controller:
        wait_until(lambda: controller.owns)
        assert platform.wait_for_end() == ("skipped", None)
        assert platform.release() == (FIRST, None, None, 1)
    with platform.controller(REQUEST, REQUEST):
        wait_until(lambda: platform.stage(2) == STEPS[0])
