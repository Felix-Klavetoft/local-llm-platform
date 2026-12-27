import asyncio
import json
import os
import signal
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NamedTuple
lazy from collections.abc import Callable

import httpx2

from integration.parts import POSTGRES_IMAGE, Finished, Key, run
from tests import fake_model
from tests.test_gateway import ask

if TYPE_CHECKING:
    from collections.abc import Generator

ROOT = Path(__file__).parent.parent
SCRIPT = str(ROOT / "scripts" / "cluster.sh")
DEPLOY_KEY_IS_LEFT = 69
CHART = str(ROOT / "chart")
NAMESPACE = "local-llm-platform"
START_SECONDS = 240
KEPT_CONNECTIONS = 4
SETTINGS = {
    "GATEWAY_MODEL_URL": "http://fake-model:8001",
    "GATEWAY_MODEL_NAME": fake_model.MODEL,
}
SUPERVISOR_KEY = "made-up-key-of-the-supervisor-000"
MODEL_PORT = "--set=gateway.modelPort=8001"
POSTGRES = {"app.kubernetes.io/name": "postgres"}
GATEWAY = {"app.kubernetes.io/name": "gateway"}
CONTROLLER = {"app.kubernetes.io/name": "release-controller"}
PROMETHEUS = {"app.kubernetes.io/name": "prometheus"}
GRAFANA = {"app.kubernetes.io/name": "grafana"}
FAKE_MODEL = {"app": "fake-model"}
STRANGER = {"app": "stranger"}
CONTAINER_LIMITS = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
}
POD_LIMITS = {
    "runAsNonRoot": True,
    "seccompProfile": {"type": "RuntimeDefault"},
}
CALL_FAKE_MODEL = """
import sys
from urllib.request import Request, urlopen

method, path = sys.argv[1:]
print(urlopen(Request("http://127.0.0.1:8001" + path, method=method)).read().decode())
"""
TRY_TO_CONNECT = """
import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor

def is_open(address):
    try:
        socket.create_connection(address, timeout=3)
    except TimeoutError:
        return False
    return True

places = json.loads(sys.argv[1])
with ThreadPoolExecutor() as threads:
    answers = threads.map(is_open, map(tuple, places.values()))
    print(json.dumps([place for place, answer in zip(places, answers) if answer]))
"""


def start_command(*options: str, **settings: str) -> list[str]:
    values = [
        f"--set-string=gateway.settings.{name}={value}"
        for name, value in (SETTINGS | settings).items()
    ]
    return [SCRIPT, "start", MODEL_PORT, *values, *options]


class Pod(NamedTuple):
    name: str
    is_ready: bool
    is_ending: bool
    restarts: int
    container_id: str
    failures_to_prepare: int


def read_pod(pod: dict[str, Any]) -> Pod:
    nothing: list[dict[str, Any]] = [{}]
    [status] = pod["status"].get("containerStatuses") or nothing
    [prepare] = pod["status"].get("initContainerStatuses") or nothing
    return Pod(
        pod["metadata"]["name"],
        status.get("ready", False),
        "deletionTimestamp" in pod["metadata"],
        status.get("restartCount", 0),
        status.get("containerID", "").rpartition("/")[2],
        prepare.get("restartCount", 0),
    )


def fake_model_manifest(image: str) -> str:
    container = {
        "name": "fake-model",
        "image": image,
        "command": ["uvicorn", "--factory", "fake_model:create_app"],
        "args": ["--host=0.0.0.0", "--port=8001", "--app-dir=/fake"],
        "readinessProbe": {"tcpSocket": {"port": 8001}, "periodSeconds": 1},
        "securityContext": CONTAINER_LIMITS,
        "volumeMounts": [{"name": "code", "mountPath": "/fake"}],
    }
    pod = {
        "terminationGracePeriodSeconds": 0,
        "securityContext": POD_LIMITS,
        "containers": [container],
        "volumes": [{"name": "code", "configMap": {"name": "fake-model"}}],
    }
    code = Path(fake_model.__file__).read_text()
    ports = [{"port": 8001}]
    parts = [
        ("v1", "ConfigMap", {"data": {"fake_model.py": code}}),
        ("v1", "Service", {"spec": {"selector": FAKE_MODEL, "ports": ports}}),
        (
            "apps/v1",
            "Deployment",
            {
                "spec": {
                    "selector": {"matchLabels": FAKE_MODEL},
                    "template": {"metadata": {"labels": FAKE_MODEL}, "spec": pod},
                },
            },
        ),
    ]
    metadata = {"name": "fake-model"}
    items = [
        {"apiVersion": version, "kind": kind, "metadata": metadata} | rest
        for version, kind, rest in parts
    ]
    gateway, controller, prometheus, model = (
        {"podSelector": {"matchLabels": labels}}
        for labels in (GATEWAY, CONTROLLER, PROMETHEUS, FAKE_MODEL)
    )
    from_platform = [{"from": [gateway, controller, prometheus], "ports": ports}]
    to_model = [{"to": [model], "ports": ports}]
    items += [
        network_policy("fake", FAKE_MODEL, ingress=from_platform),
        network_policy("gateway-to-fake", GATEWAY, egress=to_model),
        network_policy("controller-to-fake", CONTROLLER, egress=to_model),
        network_policy("prometheus-to-fake", PROMETHEUS, egress=to_model),
    ]
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": items})


def network_policy(
    name: str,
    labels: dict[str, str],
    **rules: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": name},
        "spec": {
            "podSelector": {"matchLabels": labels},
            "policyTypes": [kind.capitalize() for kind in rules],
        }
        | rules,
    }


def stranger_manifest(image: str) -> str:
    container = {
        "name": "stranger",
        "image": image,
        "command": ["sleep", "infinity"],
        "securityContext": CONTAINER_LIMITS,
    }
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "stranger", "labels": STRANGER},
        "spec": {
            "terminationGracePeriodSeconds": 0,
            "securityContext": POD_LIMITS,
            "containers": [container],
        },
    }
    return json.dumps(pod)


class Cluster:
    def __init__(self, name: str) -> None:
        self.name = name
        self.engine = os.environ.get("KIND_EXPERIMENTAL_PROVIDER", "docker")
        self.node = f"{name}-control-plane"
        self.port = os.environ.get("CLUSTER_PORT", "8080")
        state = Path.home() / ".local/state/local-llm-platform/clusters"
        self.kubeconfig = state / f"{name}.kubeconfig"
        self.variables = {
            "CLUSTER_NAME": name,
            "CLUSTER_PORT": self.port,
            "KUBECONFIG": str(self.kubeconfig),
            "RELAY_KEY": fake_model.KEY,
            "SUPERVISOR_KEY": SUPERVISOR_KEY,
        }

    def tool(self, *command: str) -> Finished:
        return run(*command, **self.variables)

    def must(self, *command: str) -> str:
        done = self.tool(*command)
        if done.code != 0:
            message = (
                f"{' '.join(command)} ended with {done.code}: {done.out}{done.err}"
            )
            raise RuntimeError(message)
        return done.out

    def kubectl(self, *arguments: str) -> str:
        return self.must("kubectl", f"--namespace={NAMESPACE}", *arguments)

    def read(self, *arguments: str) -> dict[str, Any]:
        return json.loads(self.kubectl("get", "--output=json", *arguments))

    def start(
        self,
        *options: str,
        port: str | None = None,
        **settings: str,
    ) -> Finished:
        variables = self.variables
        if port is not None:
            variables = variables | {"CLUSTER_PORT": port}
        return run(*start_command(*options, **settings), **variables)

    def must_start(self, *options: str, **settings: str) -> None:
        done = self.start(*options, **settings)
        if done.code != 0:
            raise RuntimeError(done.out + done.err)

    def nodes(self) -> list[str]:
        only = f"--filter=label=io.x-k8s.kind.cluster={self.name}"
        return self.must(self.engine, "ps", "--all", "--quiet", only).split()

    @contextmanager
    def made_by_somebody_else(self) -> Generator[None]:
        self.must(
            self.engine,
            "create",
            f"--name={self.node}",
            f"--label=io.x-k8s.kind.cluster={self.name}",
            "--label=io.x-k8s.kind.role=control-plane",
            POSTGRES_IMAGE,
        )
        try:
            yield
        finally:
            self.must(self.engine, "rm", "--force", "--volumes", self.node)

    def pending_releases(self) -> list[str]:
        states = "pending-install,pending-upgrade,pending-rollback"
        return self.tool(
            "kubectl",
            f"--namespace={NAMESPACE}",
            "get",
            "secret",
            f"--selector=owner=helm,status in ({states})",
            "--output=name",
        ).out.split()

    def is_half_installed(self) -> bool:
        get = ("kubectl", f"--namespace={NAMESPACE}", "get", "service", "gateway")
        return self.tool(*get).code == 0 and bool(self.pending_releases())

    def wait_for_pending_release(self) -> None:
        deadline = time.monotonic() + START_SECONDS
        while not self.pending_releases():
            if time.monotonic() > deadline:
                raise TimeoutError
            time.sleep(0.2)

    def kill_start(
        self,
        is_time: Callable[[], object],
        *options: str,
        **settings: str,
    ) -> None:
        async def start_and_kill(output: IO[bytes]) -> None:
            process = await asyncio.create_subprocess_exec(
                *start_command(*options, **settings),
                env=os.environ | self.variables,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )
            try:
                async with asyncio.timeout(START_SECONDS):
                    while True:
                        if await asyncio.to_thread(is_time):
                            break
                        await asyncio.sleep(0.2)
            finally:
                if sys.platform != "win32":
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                await process.wait()

        with tempfile.TemporaryFile() as output:
            try:
                asyncio.run(start_and_kill(output))
            except TimeoutError:
                output.seek(0)
                raise TimeoutError(output.read().decode()) from None

    def remove(self) -> None:
        removed = self.tool(SCRIPT, "remove")
        if removed.code not in {0, DEPLOY_KEY_IS_LEFT}:
            raise RuntimeError(removed.out + removed.err)

    def limit_memory(self, limit: str) -> None:
        limits = (f"--memory={limit}", f"--memory-swap={limit}")
        self.must(self.engine, "update", *limits, self.node)

    def image(self) -> str:
        values = self.must(
            "helm",
            "get",
            "values",
            "platform",
            f"--namespace={NAMESPACE}",
            "--output=json",
        )
        return json.loads(values)["gateway"]["image"]

    def add_fake_model(self) -> None:
        self.apply(fake_model_manifest(self.image()))
        self.wait_for_rollout("deployment/fake-model")

    @contextmanager
    def stranger(self, namespace: str) -> Generator[None]:
        where = f"--namespace={namespace}"
        self.apply(stranger_manifest(self.image()), where)
        try:
            self.kubectl(
                "wait",
                where,
                "--for=condition=Ready",
                "pod/stranger",
                f"--timeout={START_SECONDS}s",
            )
            yield
        finally:
            self.kubectl("delete", where, "pod/stranger")

    @contextmanager
    def stranger_may_send(self, namespace: str) -> Generator[None]:
        where = f"--namespace={namespace}"
        policy = network_policy("let-stranger-send", STRANGER, egress=[{}])
        self.apply(json.dumps(policy), where)
        try:
            yield
        finally:
            self.kubectl("delete", where, "networkpolicy/let-stranger-send")

    def address(self, labels: dict[str, str]) -> str:
        [(name, value)] = labels.items()
        [pod] = self.read("pods", f"--selector={name}={value}")["items"]
        return self.address_of(pod["metadata"]["name"])

    def address_of(self, pod: str) -> str:
        return self.read("pod", pod)["status"]["podIP"]

    def reached_by(
        self,
        pod: str,
        namespace: str,
        places: dict[str, tuple[str, int]],
    ) -> set[str]:
        answer = self.kubectl(
            "exec",
            f"--namespace={namespace}",
            pod,
            "--",
            "python",
            "-c",
            TRY_TO_CONNECT,
            json.dumps(places),
        )
        return set(json.loads(answer))

    def reaches_without_python(self, pod: str, address: str, port: int) -> bool:
        script = 'nc -z -w 3 "$0" "$1" && echo open || echo closed'
        shell = ("sh", "-c", script, address, str(port))
        return self.kubectl("exec", pod, "--", *shell).strip() == "open"

    def wait_for_rollout(self, name: str) -> None:
        self.kubectl("rollout", "status", name, f"--timeout={START_SECONDS}s")

    def apply(self, manifest: str, *options: str) -> str:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as file:
            file.write(manifest)
            file.flush()
            target = f"--filename={file.name}"
            return self.kubectl("apply", "--server-side", target, *options)

    def scale(self, name: str, replicas: int) -> None:
        self.kubectl("scale", name, f"--replicas={replicas}")
        self.wait_for_rollout(name)

    def call_fake_model(self, method: str, path: str) -> str:
        call = ("python", "-c", CALL_FAKE_MODEL, method, path)
        return self.kubectl("exec", "deployment/fake-model", "--", *call)

    def open_calls(self) -> int:
        return json.loads(self.call_fake_model("GET", "/calls"))["open"]

    def query(self, sql: str) -> list[str]:
        return self.kubectl(
            "exec",
            "postgres-0",
            "--",
            "psql",
            "--username=postgres",
            "--no-psqlrc",
            "--quiet",
            "--tuples-only",
            "--no-align",
            f"--command={sql}",
        ).splitlines()

    def new_key(self, team: str) -> Key:
        command = ("python", "-m", "local_llm_platform.keys", "create", team)
        text = self.kubectl("exec", "deployment/gateway", "--", *command).strip()
        return Key(text.split("-", 2)[1], text)

    def gateways(self) -> list[Pod]:
        label = "--selector=app.kubernetes.io/name=gateway"
        pods = [read_pod(pod) for pod in self.read("pods", label)["items"]]
        return [pod for pod in pods if not pod.is_ending]

    def platform_pods(self) -> list[str]:
        label = "--selector=app.kubernetes.io/name"
        return [pod["metadata"]["name"] for pod in self.read("pods", label)["items"]]

    def addresses(self, name: str) -> list[str]:
        label = f"--selector=app.kubernetes.io/name={name}"
        return [pod["status"]["podIP"] for pod in self.read("pods", label)["items"]]

    def ready_gateways(self) -> set[str]:
        return {pod.name for pod in self.gateways() if pod.is_ready}

    def wait_for_gateway(self, name: str, *, restarts: int, is_ready: bool) -> None:
        deadline = time.monotonic() + START_SECONDS
        while True:
            [pod] = [pod for pod in self.gateways() if pod.name == name]
            if (pod.restarts, pod.is_ready) == (restarts, is_ready):
                return
            if time.monotonic() > deadline:
                raise TimeoutError(pod)
            time.sleep(1)

    def freeze(self, pod: Pod) -> None:
        node = (self.engine, "exec", self.node)
        template = "{{.info.pid}}"
        inspect = ("crictl", "inspect", "--output=go-template", "--template")
        pid = self.must(*node, *inspect, template, pod.container_id).strip()
        self.must(*node, "kill", "-STOP", pid)

    def get(self, key: Key, path: str = "/v1/models") -> httpx2.Response:
        with self.client(key) as client:
            return client.get(path)

    def wait_until_keys_work(self, key: Key) -> None:
        deadline = time.monotonic() + START_SECONDS
        while (answer := self.get(key)).status_code != HTTPStatus.OK:
            if time.monotonic() > deadline:
                raise TimeoutError(answer.text)
            time.sleep(0.2)

    def chat(self, key: Key, content: str, **settings: object) -> httpx2.Response:
        with self.client(key) as client:
            return client.post("/v1/chat/completions", json=ask(content, **settings))

    def client(self, key: Key) -> httpx2.Client:
        return httpx2.Client(
            base_url=f"http://127.0.0.1:{self.port}",
            headers={"Authorization": f"Bearer {key.text}"},
            timeout=180,
            trust_env=False,
        )

    def ask_for_orders(self, key: str) -> httpx2.Response:
        url = f"http://127.0.0.1:{int(self.port) + 1}/orders"
        headers = {"Authorization": f"Bearer {key}"}
        with httpx2.Client(trust_env=False) as client:
            return client.get(url, headers=headers)

    @contextmanager
    def streams(self, key: Key) -> Generator[None]:
        is_over = False

        def chat_again_and_again() -> None:
            while not is_over:
                self.chat(key, "one two", stream=True)

        with ThreadPoolExecutor() as threads:
            chatting = [threads.submit(chat_again_and_again) for _ in range(4)]
            try:
                yield
            finally:
                is_over = True
            for each in chatting:
                each.result()

    @contextmanager
    def traffic(self, key: Key) -> Generator[list[int]]:
        statuses: list[int] = []
        is_over = False

        def ask_again_and_again(ask: Callable[[], httpx2.Response]) -> None:
            while not is_over:
                statuses.append(ask().status_code)

        with self.client(key) as kept_open, ThreadPoolExecutor() as threads:
            on_a_kept_connection = partial(kept_open.get, "/v1/models")
            asks = [partial(self.get, key), *[on_a_kept_connection] * KEPT_CONNECTIONS]
            asking = [threads.submit(ask_again_and_again, ask) for ask in asks]
            try:
                yield statuses
            finally:
                is_over = True
            for each in asking:
                each.result()
