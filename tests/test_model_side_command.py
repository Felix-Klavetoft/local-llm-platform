import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from http import HTTPStatus
from typing import TYPE_CHECKING, NamedTuple

import httpx2
import pytest
from fastapi import FastAPI
from starlette.responses import JSONResponse, Response
lazy from starlette.requests import Request

from local_llm_platform.model_side import vllm
from local_llm_platform.releases.versions import PinnedVersions
from tests.test_gateway import serve

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from concurrent.futures import Future
    from pathlib import Path
    from subprocess import Popen

if sys.platform == "win32":
    reason = "runs on macOS and Linux"
    raise pytest.skip.Exception(reason, allow_module_level=True)

KEY = "k" * 32
ORDERS_KEY = "o" * 32
ONE, TWO, THREE = VERSIONS = ("made-up-one", "made-up-two", "made-up-3.0")
CHAT = "/v1/chat/completions"
WEIGHTS = sha256(b"weights").hexdigest()
START = """
import pathlib, runpy, sys
from local_llm_platform.model_side import supervisor
from local_llm_platform.releases import versions
versions.PINNED = pathlib.Path("versions.json")
supervisor.FETCH_SECONDS = 0.05
supervisor.LATE_CHAT_SECONDS = 1
supervisor.START_SECONDS = 5
supervisor.WATCH_SECONDS = 0.1
supervisor.RETRY_SECONDS = 0.3
sys.argv[1:] = {arguments}
runpy.run_module("local_llm_platform.model_side", run_name="__main__")
"""
READY_VLLM = """#!{python}
import http.server, json, os, pathlib, signal, subprocess, sys, time
folder = pathlib.Path("vllm", pathlib.Path(sys.argv[2]).name[0])
folder.mkdir(parents=True, exist_ok=True)
starts = folder / "starts"
starts.write_text(starts.read_text() + "." if starts.exists() else ".")
child = subprocess.Popen(["sh", "-c", "trap '' TERM; echo ready; exec sleep 60"],
    stdout=subprocess.PIPE)
child.stdout.readline()
(folder / "processes").write_text(f"{{os.getpid()}} {{child.pid}}")
def stop(*_):
    (folder / "stopping").touch()
    time.sleep(0.5)
    os._exit(0)
signal.signal(signal.SIGTERM, stop)
class Handler(http.server.BaseHTTPRequestHandler):
    calls = 0
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        while body == b"hold" and not pathlib.Path("released").exists():
            time.sleep(0.01)
        while self.path == "/tokenize" and (folder / "mute").exists():
            time.sleep(0.01)
        self.send_response(200)
        self.end_headers()
        if self.path == "/tokenize":
            self.wfile.write(b'{{"count": 1}}')
        else:
            self.wfile.write(folder.name.encode())
    def do_GET(self):
        if self.path.startswith("/generations/"):
            self.send_response(200)
            self.end_headers()
            has_ended = not pathlib.Path("stuck").exists()
            self.wfile.write(json.dumps({{"ended": has_ended}},
                separators=(",", ":")).encode())
            return
        Handler.calls += 1
        is_slow = Handler.calls == 1 or (folder / "slow").exists()
        self.send_response(503 if is_slow else 200)
        if Handler.calls == 1:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(b"loading")
    def log_message(self, *_):
        pass
port = next(int(a[7:]) for a in sys.argv if a.startswith("--port="))
http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


def pinned() -> PinnedVersions:
    versions = {
        name: {
            "repository": "made-up/model",
            "revision": str(number) * 40,
            "files": [{"name": "model.safetensors", "checksum": WEIGHTS}],
            "engine": {"vllm": "1.0", "vllm_metal": "1.0"},
            "settings": {
                "max_model_len": 1,
                "max_num_seqs": 1,
                "max_num_batched_tokens": 1,
                "kv_cache_memory_bytes": 1,
            },
        }
        for number, name in enumerate(VERSIONS, 1)
    }
    return PinnedVersions.model_validate_json(
        json.dumps({"first": ONE, "versions": versions}),
    )


def wait_until(is_true: Callable[[], object]) -> None:
    deadline = time.monotonic() + 15
    while not is_true():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def is_running(process: int) -> bool:
    try:
        os.kill(process, 0)
    except ProcessLookupError:
        return False
    return True


class Mac(NamedTuple):
    folder: Path
    port: int

    def install(self, program: str) -> None:
        versions = pinned()
        (self.folder / "versions.json").write_text(versions.model_dump_json())
        for version in versions.versions.values():
            path, *folders = vllm.needed_paths(self.folder, version)
            for each in (path.parent, *folders):
                (self.folder / each).mkdir(parents=True, exist_ok=True)
            (self.folder / path).write_text(program.format(python=sys.executable))
            (self.folder / path).chmod(0o755)
            model = vllm.model_folder(self.folder, version)
            (model / "model.safetensors").symlink_to(self.folder / WEIGHTS)
        (self.folder / WEIGHTS).write_bytes(b"weights")

    @contextmanager
    def supervisor(self, *options: str) -> Generator[subprocess.Popen[str]]:
        arguments = [f"--port={self.port}", "--stop-limit=1", *options]
        (self.folder / "start.py").write_text(START.format(arguments=arguments))
        keys = {"RELAY_KEY": KEY, "SUPERVISOR_KEY": ORDERS_KEY}
        with (
            (self.folder / "log").open("a") as log,
            subprocess.Popen(
                [sys.executable, "start.py"],
                cwd=self.folder,
                env={**os.environ, "HOME": str(self.folder), **keys},
                stderr=log,
                text=True,
            ) as command,
        ):
            try:
                yield command
            finally:
                command.terminate()

    def log(self) -> str:
        return (self.folder / "log").read_text()

    def ask(self, method: str, path: str, **more: str) -> httpx2.Response:
        headers = {"Authorization": f"Bearer {KEY}"}
        if "generation" in more:
            headers["Generation-Id"] = more["generation"]
        url = f"http://127.0.0.1:{self.port}{path}"
        with httpx2.Client(trust_env=False, timeout=20) as client:
            body = more.get("body", "") if method == "POST" else None
            return client.request(method, url, headers=headers, content=body)

    def chat(self, version: str, body: str = "") -> httpx2.Response:
        return self.ask("POST", f"/versions/{version}{CHAT}", body=body)

    def state(self, generation: str) -> str:
        return self.ask("GET", f"/generations/{generation}").json()["state"]

    def answers(self, version: str) -> bool:
        try:
            health = self.ask("GET", f"/versions/{version}/health")
        except httpx2.TransportError:
            return False
        return health.status_code == HTTPStatus.OK

    def wait_for(self, *versions: str) -> None:
        wait_until(lambda: [v for v in VERSIONS if self.answers(v)] == [*versions])

    def of(self, version: str) -> Path:
        return self.folder / "vllm" / str(VERSIONS.index(version) + 1)

    def processes(self, version: str) -> list[int]:
        return [int(p) for p in (self.of(version) / "processes").read_text().split()]

    def starts(self, version: str) -> int:
        file = self.of(version) / "starts"
        return len(file.read_text()) if file.exists() else 0

    def is_stopping(self, version: str) -> bool:
        return (self.of(version) / "stopping").exists()


class Cluster:
    def __init__(self) -> None:
        self.orders: dict[str, str | None] = {}
        self.is_down = False

    def order(self, active: str, candidate: str | None = None) -> None:
        self.orders = {"active": active, "candidate": candidate}

    def app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/orders")
        def show(request: Request) -> Response:
            assert request.headers["authorization"] == f"Bearer {ORDERS_KEY}"
            if self.is_down:
                return Response("down", HTTPStatus.SERVICE_UNAVAILABLE)
            return JSONResponse(self.orders)

        return app


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    mac = Mac(tmp_path, vllm.free_port())
    mac.install(READY_VLLM)
    return mac


@pytest.fixture
def cluster() -> Cluster:
    return Cluster()


@contextmanager
def running(mac: Mac, cluster: Cluster) -> Generator[subprocess.Popen[str]]:
    with (
        serve(cluster.app()) as url,
        mac.supervisor(f"--orders={url}") as command,
    ):
        yield command


@pytest.mark.parametrize(
    "count",
    ["made-up text", "", "{}", "[]", *(f'{{"count": {x}}}' for x in ("true", -1, 5.5))],
)
def test_a_vllm_without_a_readable_token_count_is_not_ready(
    count: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vllm, "READY_POLL_SECONDS", 0)
    counts = iter([count, '{"count": 0}'])

    def answer(request: httpx2.Request) -> httpx2.Response:
        is_count = request.url.path == "/tokenize"
        return httpx2.Response(200, text=next(counts) if is_count else "")

    async def wait() -> None:
        transport = httpx2.MockTransport(answer)
        async with httpx2.AsyncClient(
            base_url="http://made-up",
            transport=transport,
        ) as client:
            await asyncio.wait_for(vllm.wait_until_ready(client), 5)

    asyncio.run(wait())

    assert next(counts, None) is None


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_one_signal_stops_both_versions_and_every_process_they_started(
    mac: Mac,
    cluster: Cluster,
    number: signal.Signals,
) -> None:
    cluster.order(ONE, TWO)
    with running(mac, cluster) as command:
        mac.wait_for(ONE, TWO)
        assert [mac.chat(name).text for name in (ONE, TWO)] == ["1", "2"]
        assert mac.ask("POST", CHAT).text == "1"
        processes = mac.processes(ONE) + mac.processes(TWO)
        assert all(map(is_running, processes))
        command.send_signal(number)
        assert command.wait(15) == 0
    assert not any(map(is_running, processes))


def test_without_a_cluster_the_first_version_runs(mac: Mac) -> None:
    with mac.supervisor("--alone"):
        mac.wait_for(ONE)
    assert "ready on http://127.0.0.1:" in mac.log()


@pytest.mark.parametrize("fault", ["another engine", "damaged weights", "no weights"])
def test_a_version_that_is_not_installed_as_pinned_never_starts(
    mac: Mac,
    cluster: Cluster,
    fault: str,
) -> None:
    model = vllm.model_folder(mac.folder, pinned().versions[TWO])
    engine = mac.folder / vllm.PACKAGES / "vllm_metal-1.0.dist-info"
    part = engine if fault == "another engine" else model / "model.safetensors"
    problem = "is missing. The README"
    if fault == "damaged weights":
        part = part.resolve()
        problem = f"{part} is damaged. Delete it"
    away = mac.folder / "away"
    part.rename(away)
    if fault == "damaged weights":
        part.write_bytes(b"weight")
    cluster.order(TWO)
    with running(mac, cluster):
        wait_until(lambda: f"version {TWO}: " in mac.log())
        assert problem in mac.log()
        assert mac.starts(TWO) == 0
        away.rename(part)
        mac.wait_for(TWO)


def test_a_supervisor_whose_port_is_taken_says_how_to_find_the_other_one(
    mac: Mac,
) -> None:
    with (
        socket.create_server(("127.0.0.1", mac.port)),
        mac.supervisor("--alone") as command,
    ):
        assert command.wait(15) == 1
    assert f"lsof -nP -iTCP:{mac.port} -sTCP:LISTEN" in mac.log()


def test_a_supervisor_refuses_an_address_for_orders_without_http(mac: Mac) -> None:
    with mac.supervisor("--orders=127.0.0.1:8081") as command:
        assert command.wait(15) == 2
    assert "such as http://127.0.0.1:8081" in mac.log()


TOO_SHORT = "--time-limit and --stop-limit have to be at least 1 second"
NO_PORT = "--port has to be from 0 to 65535"


@pytest.mark.parametrize(
    ("option", "problem"),
    [
        ("--time-limit=0", TOO_SHORT),
        ("--stop-limit=-5", TOO_SHORT),
        ("--port=65536", NO_PORT),
        ("--port=-1", NO_PORT),
    ],
)
def test_a_supervisor_refuses_a_number_that_it_cannot_work_with(
    mac: Mac,
    option: str,
    problem: str,
) -> None:
    with mac.supervisor("--alone", "--time-limit=1", "--port=0"):
        wait_until(lambda: f"version {ONE} is ready on" in mac.log())
        assert problem not in mac.log()
    with mac.supervisor("--alone", option) as command:
        assert command.wait(15) == 2
    assert mac.log().endswith(f"error: {problem}\n")
    assert mac.starts(ONE) == 1


def test_a_version_whose_file_cannot_be_written_or_deleted_stops_no_other_one(
    mac: Mac,
    cluster: Cluster,
) -> None:
    folder = mac.folder / f".local/state/local-llm-platform/running-{mac.port}"
    cluster.order(ONE)
    with running(mac, cluster) as command:
        mac.wait_for(ONE)
        (folder / f".{TWO}").mkdir()
        cluster.order(ONE, TWO)
        wait_until(lambda: mac.log().count(f"version {TWO}: ") == 2)
        reason = f"vLLM could not start: [Errno 21] Is a directory: '{folder / TWO}'"
        assert f"model side: version {TWO}: {reason}\n" in mac.log()
        mac.wait_for(ONE)
        (folder / f".{TWO}").rmdir()
        mac.wait_for(ONE, TWO)

        (folder / TWO).unlink()
        (folder / TWO).mkdir()
        cluster.order(ONE)
        wait_until(lambda: f"version {TWO} is stopped" in mac.log())
        assert "the file of a vLLM that has ended stays: " in mac.log()
        assert f"'{folder / TWO}'\n" in mac.log()
        mac.wait_for(ONE)
        assert mac.starts(ONE) == 1
        (folder / TWO).rmdir()
        command.terminate()
        assert command.wait(15) == 0


def test_only_versions_that_git_pins_can_start(mac: Mac, cluster: Cluster) -> None:
    with running(mac, cluster):
        for name in ("made-up-four", "../made-up-two", "$(touch made)", ""):
            cluster.order(ONE, name)
            mac.wait_for(ONE)
            time.sleep(0.3)
    assert "git does not pin version made-up-four" in mac.log()
    assert sorted(each.name for each in (mac.folder / "vllm").iterdir()) == ["1"]
    assert not (mac.folder / "made").exists()


def test_without_orders_the_running_versions_go_on(mac: Mac, cluster: Cluster) -> None:
    cluster.order(ONE, TWO)
    with running(mac, cluster):
        mac.wait_for(ONE, TWO)
        cluster.is_down = True
        wait_until(lambda: "no orders, so nothing changes: the answer was" in mac.log())
        time.sleep(0.5)
        mac.wait_for(ONE, TWO)
        cluster.order(ONE)
        cluster.is_down = False
        mac.wait_for(ONE)
    assert mac.starts(ONE) == mac.starts(TWO) == 1


def test_a_candidate_ends_its_answers_before_it_stops_and_the_next_one_starts(
    mac: Mac,
    cluster: Cluster,
) -> None:
    cluster.order(ONE, TWO)
    with running(mac, cluster), ThreadPoolExecutor() as threads:
        mac.wait_for(ONE, TWO)
        answer = threads.submit(mac.chat, TWO, "hold")
        time.sleep(0.3)
        cluster.order(ONE, THREE)
        mac.wait_for(ONE)
        time.sleep(0.5)
        assert not mac.is_stopping(TWO)
        assert mac.starts(THREE) == 0
        (mac.folder / "released").touch()
        assert (answer.result().status_code, answer.result().text) == (200, "2")
        mac.wait_for(ONE, THREE)
        assert not any(map(is_running, mac.processes(TWO)))
    assert mac.starts(ONE) == 1


def test_a_generation_that_does_not_end_counts_as_ended_after_a_restart(
    mac: Mac,
) -> None:
    with mac.supervisor("--alone"):
        mac.wait_for(ONE)
        first = mac.processes(ONE)
        (mac.folder / "stuck").touch()
        assert mac.ask("POST", CHAT, generation="one").status_code == 200
        assert mac.state("one") == "running"
        wait_until(lambda: mac.state("one") == "ended")
        assert not any(map(is_running, first))
        mac.wait_for(ONE)
        assert mac.starts(ONE) == 2


def test_a_killed_supervisor_leaves_no_copy_and_its_promises_are_kept(
    mac: Mac,
    cluster: Cluster,
) -> None:
    cluster.order(ONE, TWO)
    with running(mac, cluster) as command:
        mac.wait_for(ONE, TWO)
        assert mac.state("one") == "unknown"
        first = mac.processes(ONE) + mac.processes(TWO)
        command.kill()
        command.wait()
    with running(mac, cluster):
        mac.wait_for(ONE, TWO)
        assert not any(map(is_running, first))
        assert mac.ask("POST", CHAT, generation="one").status_code == 409
        assert mac.state("one") == "unknown"


def test_a_group_that_does_not_end_after_a_crash_stops_the_next_start(
    mac: Mac,
) -> None:
    folder = mac.folder / f".local/state/local-llm-platform/running-{mac.port}"
    folder.mkdir(parents=True)
    (folder / ONE).write_text(str(os.getpgid(0)))
    with mac.supervisor("--alone") as command:
        assert command.wait(20) == 1
    assert f"process group {os.getpgid(0)} of an earlier run still exists" in mac.log()
    assert mac.starts(ONE) == 0


def test_a_vllm_that_an_older_relay_left_stops_the_next_start(mac: Mac) -> None:
    folder = mac.folder / ".local/state/local-llm-platform"
    folder.mkdir(parents=True)
    (folder / f"vllm-{mac.port}").write_text(str(os.getpgid(0)))
    with mac.supervisor("--alone") as command:
        assert command.wait(20) == 1
    assert f"process group {os.getpgid(0)} of an earlier run still exists" in mac.log()
    assert mac.starts(ONE) == 0


class Stage:
    def __init__(self, mac: Mac, cluster: Cluster, command: Popen[str]) -> None:
        self.mac, self.cluster, self.command = mac, cluster, command
        self.threads = ThreadPoolExecutor()
        self.engine = mac.folder / vllm.PACKAGES / "vllm_metal-1.0.dist-info"
        self.away = self.engine.with_name("away")
        self.answers: list[Future[httpx2.Response]] = []
        mac.of(TWO).mkdir(parents=True)

    def hold(self, version: str) -> None:
        self.answers.append(self.threads.submit(self.mac.chat, version, "hold"))
        time.sleep(0.3)

    def says(self, text: str) -> None:
        wait_until(lambda: f"version {TWO}{text}" in self.mac.log())

    def resting(self) -> None:
        self.mac.wait_for(ONE)
        self.engine.rename(self.away)
        self.cluster.order(ONE, TWO)
        self.says(": ")

    def starting(self) -> None:
        (self.mac.of(TWO) / "slow").touch()
        self.cluster.order(ONE, TWO)
        self.mac.wait_for(ONE)
        wait_until(lambda: self.mac.starts(TWO) == 1)

    def ready(self) -> None:
        self.cluster.order(ONE, TWO)
        self.mac.wait_for(ONE, TWO)

    def taking_late_chats(self) -> None:
        self.ready()
        self.unordered()
        self.says(" is no longer ordered")

    def draining(self) -> None:
        self.ready()
        self.hold(TWO)
        self.unordered()
        self.mac.wait_for(ONE)

    def stopping(self) -> None:
        self.taking_late_chats()
        wait_until(lambda: self.mac.is_stopping(TWO))

    def ordered_again(self) -> None:
        self.cluster.order(ONE, TWO)

    def unordered(self) -> None:
        self.cluster.order(ONE)

    def ends(self) -> None:
        os.kill(self.mac.processes(TWO)[0], signal.SIGKILL)

    def hangs(self) -> None:
        (self.mac.of(TWO) / "mute").touch()
        self.says(": vLLM")
        (self.mac.of(TWO) / "mute").unlink()

    def signal(self) -> None:
        self.hold(ONE)
        self.command.send_signal(signal.SIGINT)
        wait_until(lambda: "stopping, answers get" in self.mac.log())

    def let_go(self) -> None:
        (self.mac.of(TWO) / "slow").unlink(missing_ok=True)
        if self.away.exists():
            self.away.rename(self.engine)


SAME, NEW, NONE = "the same vLLM goes on", "a new vLLM starts", "no vLLM is left"
LIFE_OF_A_VERSION = [
    (Stage.resting, Stage.unordered, NONE),
    (Stage.resting, Stage.signal, NONE),
    (Stage.starting, Stage.unordered, NONE),
    (Stage.starting, Stage.ends, NEW),
    (Stage.starting, Stage.hangs, NEW),
    (Stage.starting, Stage.signal, NONE),
    (Stage.ready, Stage.unordered, NONE),
    (Stage.ready, Stage.ends, NEW),
    (Stage.ready, Stage.hangs, NEW),
    (Stage.ready, Stage.signal, NONE),
    (Stage.taking_late_chats, Stage.ordered_again, SAME),
    (Stage.draining, Stage.ordered_again, SAME),
    (Stage.draining, Stage.ends, NONE),
    (Stage.draining, Stage.hangs, NONE),
    (Stage.draining, Stage.signal, NONE),
    (Stage.stopping, Stage.ordered_again, NEW),
    (Stage.stopping, Stage.signal, NONE),
]


@pytest.mark.parametrize(
    ("state", "event", "result"),
    LIFE_OF_A_VERSION,
    ids=lambda part: part if isinstance(part, str) else part.__name__,
)
def test_each_event_in_the_life_of_a_version_ends_as_the_table_says(
    mac: Mac,
    cluster: Cluster,
    state: Callable[[Stage], None],
    event: Callable[[Stage], None],
    result: str,
) -> None:
    cluster.order(ONE)
    with running(mac, cluster) as command:
        stage = Stage(mac, cluster, command)
        state(stage)
        starts = mac.starts(TWO)
        event(stage)
        stage.let_go()
        if result == NEW:
            wait_until(lambda: mac.starts(TWO) == starts + 1)
            mac.wait_for(ONE, TWO)
        else:
            time.sleep(1.5)
            assert mac.starts(TWO) == starts
        if result == SAME:
            mac.wait_for(ONE, TWO)
            assert mac.starts(TWO) == starts
        (mac.folder / "released").touch()
        if event is Stage.signal:
            assert command.wait(15) == 0
            assert stage.answers[-1].result().text == "1"
        elif result == NONE:
            mac.wait_for(ONE)
        if result == NONE and starts:
            wait_until(lambda: not any(map(is_running, mac.processes(TWO))))
        if state is Stage.draining and result == SAME:
            assert stage.answers[0].result().text == "2"
        assert mac.starts(ONE) == 1
