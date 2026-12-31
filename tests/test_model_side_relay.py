import http.client
import json
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import httpx2
import pytest
import uvicorn
from starlette.responses import Response

from local_llm_platform.model_side.copies import Copy
from local_llm_platform.model_side.generations import Generations
from local_llm_platform.model_side.inside_vllm.generation_status import GenerationStatus
from local_llm_platform.model_side.relay import Relay
from tests.fake_engine import FakeEngine, with_engine

if TYPE_CHECKING:
    from collections.abc import Generator

    from starlette.types import ASGIApp, Receive, Scope, Send

KEY = "relay-key"
VERSION = "made-up-4bit-1.0"
VLLM_KEY = "vllm-key"
CHAT = "/v1/chat/completions"
ALLOWED = [
    ("POST", CHAT),
    ("POST", "/tokenize"),
    ("GET", "/health"),
    ("GET", "/metrics"),
]
OF_THE_VERSION = [
    ("POST", CHAT),
    ("POST", "/tokenize"),
    ("GET", "/health"),
]
GPU = "/metrics/gpu"
LONG_SECONDS = 30.0
SHORT_SECONDS = 0.5


@pytest.fixture(autouse=True)
def _key_of_vllm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VLLM_API_KEY", VLLM_KEY)


class FakeVllm:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[bytes, bytes], bytes]] = []
        self.arrived = threading.Event()
        self.left = threading.Event()
        self.engine = FakeEngine()
        self.app = with_engine(GenerationStatus(self), self.engine)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["path"].startswith("/generations/"):
            await Response(status_code=404)(scope, receive, send)
            return
        body = (await receive())["body"]
        headers = dict(scope["headers"])
        self.requests.append((scope["method"], scope["path"], headers, body))
        self.arrived.set()
        with self.engine.generating(headers.get(b"x-request-id", b"").decode()):
            await self.answer(body, receive, send)

    async def answer(self, body: bytes, receive: Receive, send: Send) -> None:
        kind = json.loads(body or b"{}").get("kind", "refuse")
        content_type = (b"content-type", b"text/event-stream")
        start = {"type": "http.response.start", "headers": [content_type]}
        if kind == "refuse":
            await send({**start, "status": 400})
            await send({"type": "http.response.body", "body": b"vLLM says no"})
            return
        if kind != "wait":
            await send({**start, "status": 200})
            piece = {"type": "http.response.body", "body": b"data: 1\n\n"}
            await send({**piece, "more_body": True})
        if kind == "break":
            return
        if kind == "whole":
            await send({"type": "http.response.body"})
            return
        while (await receive())["type"] != "http.disconnect":
            pass
        self.left.set()


@contextmanager
def serving(app: ASGIApp) -> Generator[int]:
    config = uvicorn.Config(
        app,
        port=0,
        lifespan="off",
        log_level="critical",
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    listener = config.bind_socket()
    listener.listen()
    thread = threading.Thread(target=server.run, args=([listener],))
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join()


async def read_gpu() -> float:
    return 4.5


@contextmanager
def relay_to(
    port: int,
    longest_seconds: float,
    stop_seconds: float = LONG_SECONDS,
) -> Generator[int]:
    client = httpx2.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Authorization": f"Bearer {VLLM_KEY}"},
        timeout=None,
        trust_env=False,
    )
    with TemporaryDirectory() as folder:
        generations = Generations(Path(folder, "refused"))
        copy = Copy(client, generations, stop_seconds)
        copy.closed.clear()
        relay = Relay(generations, KEY, longest_seconds, read_gpu)
        relay.copies[VERSION] = copy
        relay.active = VERSION
        with serving(relay) as relay_port:
            yield relay_port


@contextmanager
def ask(
    port: int,
    method: str = "POST",
    path: str = CHAT,
    kind: str = "refuse",
    **headers: str,
) -> Generator[http.client.HTTPConnection]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {
        name.replace("_", "-"): value
        for name, value in ({"authorization": f"Bearer {KEY}"} | headers).items()
        if value
    }
    body = json.dumps({"kind": kind}) if method == "POST" else None
    connection.request(method, path, body, headers)
    try:
        yield connection
    finally:
        connection.close()


def state(port: int, generation: str) -> str:
    with ask(port, "GET", f"/generations/{generation}") as connection:
        response = connection.getresponse()
        assert response.status == 200
        return json.loads(response.read())["state"]


def wait_for_state(port: int, generation: str, wanted: str) -> None:
    deadline = time.monotonic() + 5
    while (now := state(port, generation)) != wanted:
        assert time.monotonic() < deadline, now
        time.sleep(0.02)


@pytest.mark.parametrize(
    ("method", "path"),
    [*ALLOWED, ("GET", GPU), ("GET", "/v1/models"), ("GET", "/generations/one")],
)
@pytest.mark.parametrize("authorization", ["", "Bearer wrong", f"Basic {KEY}", KEY])
def test_no_path_answers_without_the_key(
    method: str,
    path: str,
    authorization: str,
) -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, method, path, authorization=authorization) as connection,
    ):
        assert connection.getresponse().status == 401
    assert vllm.requests == []


@pytest.mark.parametrize(("method", "path"), ALLOWED)
def test_allowed_paths_reach_vllm_with_its_own_key(method: str, path: str) -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, method, path) as connection,
    ):
        response = connection.getresponse()
        assert (response.status, response.read()) == (400, b"vLLM says no")
        assert response.headers["content-type"] == "text/event-stream"
    [(seen_method, seen_path, headers, body)] = vllm.requests
    assert (seen_method, seen_path) == (method, path)
    assert headers[b"authorization"] == f"Bearer {VLLM_KEY}".encode()
    assert body == (b'{"kind": "refuse"}' if method == "POST" else b"")


@pytest.mark.parametrize(("method", "path"), OF_THE_VERSION)
def test_the_running_version_answers_under_its_name(method: str, path: str) -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, method, f"/versions/{VERSION}{path}") as connection,
    ):
        response = connection.getresponse()
        assert (response.status, response.read()) == (400, b"vLLM says no")
    [(seen_method, seen_path, *_)] = vllm.requests
    assert (seen_method, seen_path) == (method, path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/models"),
        ("POST", "/v1/completions"),
        ("GET", CHAT),
        ("POST", "/metrics"),
        ("GET", "//metrics"),
        ("GET", "/metrics/"),
        ("POST", GPU),
        ("GET", f"{GPU}/"),
        ("GET", "/%6detrics"),
        ("POST", "/v1/chat%2Fcompletions"),
        ("GET", "/v1/../metrics"),
        ("GET", "/metrics/../v1/models"),
        ("GET", "http://127.0.0.1/metrics"),
        ("GET", "/generations/"),
        ("GET", "/generations/one/two"),
        ("GET", "/generations/%6fne"),
        ("POST", "/generations/one"),
        ("POST", f"/versions/another{CHAT}"),
        ("POST", f"/versions/{VERSION}/another{CHAT}"),
        ("GET", f"/versions/{VERSION}/metrics"),
        ("GET", f"/versions/{VERSION}/v1/../health"),
        ("GET", f"/versions/{VERSION}"),
    ],
)
def test_other_paths_never_reach_vllm(method: str, path: str) -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, method, path) as connection,
    ):
        assert connection.getresponse().status == 404
    assert vllm.requests == []


def test_a_caller_that_hangs_up_while_streaming_stops_vllm() -> None:
    vllm = FakeVllm()
    with serving(vllm.app) as vllm_port, relay_to(vllm_port, LONG_SECONDS) as port:
        with ask(port, kind="stream") as connection:
            response = connection.getresponse()
            assert response.status == 200
            assert response.readline() == b"data: 1\n"
            assert not vllm.left.is_set()
            response.close()
        assert vllm.left.wait(5)


def test_a_caller_that_hangs_up_while_waiting_stops_vllm() -> None:
    vllm = FakeVllm()
    with serving(vllm.app) as vllm_port, relay_to(vllm_port, LONG_SECONDS) as port:
        with ask(port, kind="wait"):
            assert vllm.arrived.wait(5)
            assert not vllm.left.is_set()
        assert vllm.left.wait(5)


def test_the_time_limit_stops_a_request_that_waits() -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, SHORT_SECONDS) as port,
        ask(port, kind="wait") as connection,
    ):
        assert connection.getresponse().status == 504
        assert vllm.left.wait(5)


def test_the_time_limit_breaks_off_a_stream() -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, SHORT_SECONDS) as port,
        ask(port, kind="stream") as connection,
    ):
        response = connection.getresponse()
        assert response.status == 200
        with pytest.raises(http.client.IncompleteRead) as broken:
            response.read()
        assert broken.value.partial == b"data: 1\n\n"
        assert vllm.left.wait(5)


def test_an_answer_that_vllm_breaks_off_is_not_complete_for_the_caller() -> None:
    with (
        serving(FakeVllm().app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, kind="break") as connection,
        pytest.raises(http.client.IncompleteRead),
    ):
        connection.getresponse().read()


def test_a_vllm_that_is_down_gives_502() -> None:
    with serving(FakeVllm().app) as closed_port:
        pass
    with relay_to(closed_port, LONG_SECONDS) as port, ask(port) as connection:
        assert connection.getresponse().status == 502


def test_the_gpu_is_shown_while_vllm_is_down() -> None:
    with serving(FakeVllm().app) as closed_port:
        pass
    with relay_to(closed_port, LONG_SECONDS) as port:
        with ask(port, "GET", "/metrics") as connection:
            assert connection.getresponse().status == 502
        with ask(port, "GET", GPU) as connection:
            response = connection.getresponse()
            text = response.read().decode()
    assert response.status == 200
    assert response.headers["content-type"].startswith("text/plain; version=")
    assert "\nmac_gpu_busy_seconds_total 4.5\n" in text


def test_a_generation_that_was_stopped_has_ended_while_another_one_runs() -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, kind="stream", generation_id="stays") as staying,
    ):
        assert staying.getresponse().status == 200
        with ask(port, kind="stream", generation_id="leaves") as leaving:
            response = leaving.getresponse()
            assert state(port, "leaves") == "running"
            response.close()
        wait_for_state(port, "leaves", "ended")
        assert state(port, "stays") == "running"


@pytest.mark.parametrize("kind", ["whole", "refuse", "break"])
def test_a_generation_has_ended_after_every_kind_of_answer(kind: str) -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, kind=kind, generation_id="one"),
    ):
        assert vllm.arrived.wait(5)
        wait_for_state(port, "one", "ended")


def test_a_generation_ends_while_one_with_a_longer_id_runs() -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, kind="stream", generation_id="one-beam-1") as longer,
    ):
        longer.getresponse()
        with ask(port, kind="whole", generation_id="one") as connection:
            connection.getresponse().read()
        wait_for_state(port, "one", "ended")
        assert state(port, "one-beam-1") == "running"


def test_an_unknown_generation_can_never_start_after_the_answer() -> None:
    vllm = FakeVllm()
    with serving(vllm.app) as vllm_port, relay_to(vllm_port, LONG_SECONDS) as port:
        assert state(port, "late") == "unknown"
        with ask(port, generation_id="late") as connection:
            assert connection.getresponse().status == 409
        assert state(port, "late") == "unknown"
    assert vllm.requests == []


@pytest.mark.parametrize("generation", ["one two", "one,two", "a" * 65])
def test_a_generation_id_that_cannot_be_asked_for_is_refused(generation: str) -> None:
    vllm = FakeVllm()
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS) as port,
        ask(port, generation_id=generation) as connection,
    ):
        assert connection.getresponse().status == 400
    assert vllm.requests == []


@pytest.mark.parametrize("failure", ["goes on", "engine hangs", "no status"])
def test_a_generation_that_does_not_end_in_time_closes_vllm(failure: str) -> None:
    vllm = FakeVllm()
    vllm.engine.ignores_stop = failure == "goes on"
    vllm.engine.hangs = failure == "engine hangs"
    with (
        serving(vllm if failure == "no status" else vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS, SHORT_SECONDS) as port,
        ask(port, kind="stream", generation_id="neighbour") as neighbour,
    ):
        answer = neighbour.getresponse()
        with ask(port, kind="stream", generation_id="stuck") as connection:
            connection.getresponse().close()
        with pytest.raises(http.client.IncompleteRead):
            answer.read()
        seen = len(vllm.requests)
        for method, path in ALLOWED:
            with ask(port, method, path) as refused:
                assert refused.getresponse().status == 503
        with ask(port, "GET", GPU) as shown:
            assert shown.getresponse().status == 200
        assert len(vllm.requests) == seen
        assert state(port, "stuck") == "running"
        assert state(port, "neighbour") == "running"


def test_a_chat_that_is_still_arriving_does_not_outlive_the_vllm_it_was_for() -> None:
    vllm = FakeVllm()
    vllm.engine.ignores_stop = True
    with (
        serving(vllm.app) as vllm_port,
        relay_to(vllm_port, LONG_SECONDS, SHORT_SECONDS) as port,
        closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as slow,
    ):
        slow.putrequest("POST", CHAT)
        slow.putheader("Authorization", f"Bearer {KEY}")
        slow.putheader("Content-Length", "2")
        slow.endheaders(b"{")
        with ask(port, kind="stream", generation_id="stuck") as connection:
            connection.getresponse().close()
        assert slow.getresponse().status == 503
