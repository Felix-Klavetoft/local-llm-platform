import asyncio
import gc
import json
import logging
import re
import shlex
import socket
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, asynccontextmanager, contextmanager
from functools import cache
from itertools import islice
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import asyncpg
import httpx2
import pytest
import uvicorn
from pydantic import ValidationError
from uvicorn.main import main
from uvicorn.protocols.http.h11_impl import RequestResponseCycle
lazy from fastapi import FastAPI

from local_llm_platform.gateway import completions
from local_llm_platform.gateway.app import build_app, repeat
from local_llm_platform.gateway.errors import ErrorCode
from local_llm_platform.gateway.model_server import ModelServer
from local_llm_platform.gateway.settings import Settings
from local_llm_platform.gateway.slots import Slots
from local_llm_platform.keys.quotas import (
    Caller,
    KeyRevokedError,
    KnownCaller,
    Limits,
    OverWholeQuotaError,
    PlatformChats,
    PlatformFullError,
    QuotaReachedError,
    ReleaseChangedError,
    Settlement,
    Standing,
    Tokens,
    Usage,
)
from local_llm_platform.keys.store import DatabaseDownError
from local_llm_platform.releases.state import Choice, Release
from tests import fake_model

type Json = dict[str, object]
type StartGateway = Callable[..., httpx2.Client]

WHOLE: Json = {}
STREAM: Json = {"stream": True}
MODES = [WHOLE, STREAM]
PROMPT_MARKER = "marker-in-the-prompt"
ROOT = Path(__file__).parents[1]
MONITORING = ROOT / "chart" / "monitoring"
ALERTS = MONITORING / "alerts.yaml"
DASHBOARD = MONITORING / "dashboards" / "platform.json"
CLIENT_KEY = "key-of-the-client"
SUPERVISOR_KEY = "key-of-the-supervisor"
UNCHECKED_KEY = "key-while-the-database-is-down"
CALLER = Caller("id-of-the-key", "payroll")
ACTIVE = "made-up-active"
KEY_HEADER = {"Authorization": f"Bearer {CLIENT_KEY}"}


class StandInStore:
    def __init__(self) -> None:
        self.reserved: dict[UUID, Tokens] = {}
        self.settled: list[tuple[UUID, Settlement]] = []
        self.slots: list[UUID] = []
        self.key_check_seconds = 0.0
        self.settling_seconds = 0.0
        self.is_full = False
        self.is_stuck = False
        self.finding_error: Exception | None = None
        self.choosing = 0
        self.standings = 0
        self.late = 0
        self.tries = 0
        self.kept: list[UUID] = []
        self.refusal: Exception | None = None
        self.settling_error: Exception | None = None
        self.chats: PlatformChats | None = PlatformChats(0, 0, 4)
        self.release = Release(ACTIVE, None, 0)
        self.limits = Limits(60, 100_000, 100)
        self.usage = Usage(None, 0, 42, 0)
        self.versions: list[str] = []

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[None]:
        yield

    async def clean_up(self) -> None:
        pass

    async def find_caller(self, key: str) -> KnownCaller | None:
        await asyncio.sleep(self.key_check_seconds)
        if key == UNCHECKED_KEY:
            reason = "ConnectionRefusedError"
            raise DatabaseDownError(reason)
        if key != CLIENT_KEY:
            return None
        return KnownCaller(CALLER, self.limits.concurrent_requests)

    async def find_release(self) -> Release:
        self.choosing += 1
        try:
            while True:
                if not self.is_stuck:
                    break
                await asyncio.sleep(0.01)
        finally:
            self.choosing -= 1
        if self.finding_error:
            raise self.finding_error
        return self.release

    async def find_standing(self, reservation: UUID, caller: Caller) -> Standing:
        assert (reservation in self.reserved, caller) == (False, CALLER)
        release = await self.find_release()
        chats_now = self.usage.chats_now + len(self.slots)
        usage = self.usage._replace(chats_now=chats_now)
        self.standings += 1
        number = self.standings
        while True:
            if number != self.late:
                break
            await asyncio.sleep(0.01)
        return Standing(release, self.limits, usage)

    async def keep_place(self, reservation: UUID) -> Release:
        self.kept.append(reservation)
        return self.release

    async def reserve(
        self,
        reservation: UUID,
        caller: Caller,
        choice: Choice,
        tokens: Tokens,
    ) -> bool:
        assert caller == CALLER
        self.tries += 1
        if self.refusal:
            raise self.refusal
        if choice.release != self.release:
            raise ReleaseChangedError
        if self.is_full:
            return False
        self.versions.append(choice.version)
        self.reserved[reservation] = tokens
        self.slots.append(reservation)
        return True

    async def settle(self, reservation: UUID, settlement: Settlement) -> bool:
        await asyncio.sleep(self.settling_seconds)
        if self.settling_error:
            raise self.settling_error
        self.settled.append((reservation, settlement))
        return reservation in self.slots

    async def count_chats(self) -> PlatformChats:
        if self.chats is None:
            reason = "TimeoutError"
            raise DatabaseDownError(reason)
        return self.chats

    async def find_old_slots(self) -> list[UUID]:
        return []

    async def free_slot(self, reservation: UUID) -> None:
        self.slots.remove(reservation)


@contextmanager
def serve(app: FastAPI, *, proxy_headers: bool = False) -> Generator[str]:
    config = uvicorn.Config(
        app,
        port=0,
        log_config=None,
        proxy_headers=proxy_headers,
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    with config.bind_socket() as listener:
        thread = threading.Thread(target=server.run, args=([listener],))
        thread.start()
        try:
            while not server.started:
                assert thread.is_alive()
                time.sleep(0.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join()


@pytest.fixture(scope="module")
def model_client() -> Iterator[httpx2.Client]:
    with (
        serve(fake_model.create_app()) as url,
        httpx2.Client(base_url=url, trust_env=False) as client,
    ):
        yield client


@pytest.fixture
def model(model_client: httpx2.Client) -> httpx2.Client:
    model_client.delete("/calls")
    return model_client


@pytest.fixture(scope="module")
def shared_store() -> StandInStore:
    return StandInStore()


@pytest.fixture
def store(shared_store: StandInStore) -> Iterator[StandInStore]:
    vars(shared_store).update(vars(StandInStore()))
    yield shared_store
    vars(shared_store).update(vars(StandInStore()))


@pytest.fixture(scope="module")
def start_gateway(
    model_client: httpx2.Client,
    shared_store: StandInStore,
) -> Iterator[StartGateway]:
    with ExitStack() as stack:

        @cache
        def start(**changes: str) -> httpx2.Client:
            values = {
                "GATEWAY_MODEL_URL": str(model_client.base_url),
                "GATEWAY_MODEL_KEY": fake_model.KEY,
                "GATEWAY_MODEL_NAME": fake_model.MODEL,
                "GATEWAY_DATABASE_URL": "postgresql://127.0.0.1/unused",
                "GATEWAY_MAX_BODY_BYTES": "2000",
                "GATEWAY_MAX_ANSWER_TOKENS": "20",
                "GATEWAY_MAX_CONTEXT_TOKENS": "50",
                **{f"GATEWAY_{name.upper()}": value for name, value in changes.items()},
            }
            app = build_app(Settings.model_validate(values), shared_store)
            url = stack.enter_context(serve(app))
            client = httpx2.Client(
                base_url=url,
                headers=KEY_HEADER,
                trust_env=False,
                timeout=30,
            )
            return stack.enter_context(client)

        yield start


def test_a_failure_while_a_server_runs_leaves_no_thread_behind() -> None:
    threads = threading.active_count()

    with pytest.raises(ZeroDivisionError), serve(fake_model.create_app()):
        raise ZeroDivisionError

    assert threading.active_count() == threads


def ask(content: object = "one two three", **settings: object) -> Json:
    messages = [{"role": "user", "content": content}]
    return {"model": fake_model.MODEL, "messages": messages} | settings


def post(gateway: httpx2.Client, body: Json) -> httpx2.Response:
    return gateway.post("/v1/chat/completions", json=body)


def error_code(response: httpx2.Response) -> str:
    return response.json()["error"]["code"]


def events(response: httpx2.Response) -> list[str]:
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    return [event.removeprefix("data: ") for event in response.text.split("\n\n")][:-1]


@contextmanager
def open_chat(
    gateway: httpx2.Client,
    body: Json,
    missing_bytes: int = 0,
    key: str = CLIENT_KEY,
    more_headers: bytes = b"",
) -> Generator[socket.socket]:
    content = json.dumps(body).encode()
    address = (gateway.base_url.host, gateway.base_url.port or 0)
    with socket.create_connection(address) as client:
        client.sendall(
            b"POST /v1/chat/completions HTTP/1.1\r\nHost: gateway\r\n"
            b"%sAuthorization: Bearer %s\r\nContent-Length: %d\r\n\r\n%s"
            % (more_headers, key.encode(), len(content) + missing_bytes, content),
        )
        yield client


def chat_calls(model: httpx2.Client) -> list[dict[str, Any]]:
    return model.get("/calls").json()["received"]


def wait_for_open_calls(model: httpx2.Client, count: int) -> None:
    deadline = time.monotonic() + 10
    while model.get("/calls").json()["open"] != count:
        assert time.monotonic() < deadline, f"the model never had {count} open calls"
        time.sleep(0.01)


@pytest.fixture(scope="module")
def closed_url() -> str:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{listener.getsockname()[1]}"


def test_health_check_answers_ok_without_a_model(
    start_gateway: StartGateway,
    closed_url: str,
) -> None:
    response = start_gateway(model_url=closed_url).get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_follows_the_active_version(
    start_gateway: StartGateway,
    model: httpx2.Client,
    closed_url: str,
) -> None:
    assert start_gateway().get("/readyz").status_code == 200
    model.put(f"/stopped-version/{ACTIVE}")
    assert start_gateway().get("/readyz").status_code == 503
    model.put("/stopped-version/another")
    assert start_gateway(model_url=closed_url).get("/readyz").status_code == 503
    assert start_gateway(model_key="another-key").get("/readyz").status_code == 503


def test_the_supervisor_gets_its_orders_with_its_own_key(
    start_gateway: StartGateway,
    model: httpx2.Client,
    store: StandInStore,
    orders_port: str,
) -> None:
    url = f"http://127.0.0.1:{orders_port}/orders"
    gateway = start_gateway(orders_port=orders_port, supervisor_key=SUPERVISOR_KEY)

    def answer(key: str) -> httpx2.Response:
        headers = {"Authorization": f"Bearer {key}"}
        return httpx2.get(url, headers=headers, trust_env=False)

    model.put(f"/stopped-version/{ACTIVE}")
    store.release = Release(ACTIVE, fake_model.CANDIDATE, 0)
    assert gateway.get("/readyz").status_code == 503
    assert answer(SUPERVISOR_KEY).json() == {
        "active": ACTIVE,
        "candidate": fake_model.CANDIDATE,
    }
    for key in (CLIENT_KEY, fake_model.KEY, f"{SUPERVISOR_KEY}x"):
        assert answer(key).status_code == 401
    refused = gateway.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {SUPERVISOR_KEY}"},
    )
    assert refused.status_code == 401
    assert gateway.get("/orders").status_code == 404


def test_models_lists_the_model(start_gateway: StartGateway) -> None:
    response = start_gateway().get("/v1/models")

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()["data"]] == [fake_model.MODEL]


@pytest.mark.parametrize(
    "authorization",
    [
        [],
        [""],
        ["Bearer"],
        [CLIENT_KEY],
        [f"Basic {CLIENT_KEY}"],
        [f"Bearer{CLIENT_KEY}"],
        [f"Bearer {CLIENT_KEY} {CLIENT_KEY}"],
        [f"Bearer {CLIENT_KEY}, Bearer {CLIENT_KEY}"],
        [f"Bearer {CLIENT_KEY}\xe5"],
        [f"Bearer {CLIENT_KEY}x"],
        [f"Bearer {CLIENT_KEY[:-1]}"],
        [f"Bearer {CLIENT_KEY}", f"Bearer {CLIENT_KEY}"],
        [f"Bearer {CLIENT_KEY}", "Bearer unknown-key"],
    ],
)
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/models"),
        ("POST", "/v1/chat/completions"),
        ("GET", "/v1/no-such-path"),
        ("GET", "/v1%2Fmodels"),
    ],
)
def test_without_one_active_key_nothing_under_v1_answers(
    start_gateway: StartGateway,
    model: httpx2.Client,
    method: str,
    path: str,
    authorization: list[str],
) -> None:
    headers = [(b"Authorization", value.encode("latin-1")) for value in authorization]
    with httpx2.Client(base_url=start_gateway().base_url, trust_env=False) as client:
        response = client.request(method, path, headers=headers, json=ask())

    assert response.status_code == 401
    assert error_code(response) == "invalid_api_key"
    assert response.headers["www-authenticate"] == "Bearer"
    assert chat_calls(model) == []


@pytest.mark.parametrize("scheme", ["Bearer ", "bearer ", "BEARER  "])
def test_an_active_key_opens_v1(start_gateway: StartGateway, scheme: str) -> None:
    headers = {"Authorization": f"{scheme}{CLIENT_KEY}"}

    assert start_gateway().get("/v1/models", headers=headers).status_code == 200
    assert start_gateway().get("/v1/no-such-path", headers=headers).status_code == 404


def test_a_key_that_cannot_be_checked_gives_503(
    start_gateway: StartGateway,
    model: httpx2.Client,
) -> None:
    gateway = start_gateway()
    headers = {"Authorization": f"Bearer {UNCHECKED_KEY}"}

    response = gateway.post("/v1/chat/completions", json=ask(), headers=headers)

    assert response.status_code == 503
    assert error_code(response) == "keys_unavailable"
    assert chat_calls(model) == []
    assert gateway.get("/healthz", headers=headers).status_code == 200


def test_an_answer_comes_back_and_the_model_gets_the_gateways_key(
    start_gateway: StartGateway,
    model: httpx2.Client,
) -> None:
    response = start_gateway().post(
        "/v1/chat/completions",
        json=ask("hej då 你好", temperature=0, stop=["x"], max_tokens=2),
    )

    assert response.status_code == 200
    choice = response.json()["choices"][0]
    assert choice["message"]["content"] == "hej då"
    assert choice["finish_reason"] == "length"
    [call] = chat_calls(model)
    assert call["headers"]["authorization"] == f"Bearer {fake_model.KEY}"
    assert call["body"] == {
        "model": fake_model.MODEL,
        "messages": [{"role": "user", "content": "hej då 你好"}],
        "temperature": 0,
        "stop": ["x"],
        "max_completion_tokens": 2,
    }


@pytest.mark.parametrize(
    ("share_and_stopped", "expected"),
    [
        ((0, "none"), (ACTIVE, 3)),
        ((100, "none"), (fake_model.CANDIDATE, 8)),
        ((100, fake_model.CANDIDATE), (ACTIVE, 3)),
    ],
)
def test_the_chosen_version_counts_the_prompt_and_answers(
    start_gateway: StartGateway,
    model: httpx2.Client,
    store: StandInStore,
    share_and_stopped: tuple[int, str],
    expected: tuple[str, int],
) -> None:
    share, stopped = share_and_stopped
    version, prompt_tokens = expected
    store.release = Release(ACTIVE, fake_model.CANDIDATE, share)
    model.put(f"/stopped-version/{stopped}")

    responses = [post(start_gateway(), ask(max_tokens=9)) for _ in range(5)]

    assert [each.status_code for each in responses] == [200] * 5
    assert [call["version"] for call in chat_calls(model)] == [version] * 5
    assert store.versions == [version] * 5
    assert list(store.reserved.values()) == [Tokens(prompt_tokens, 9)] * 5


def test_a_stream_has_the_text_the_usage_and_an_end(
    start_gateway: StartGateway,
) -> None:
    body = ask("a\u2028b c", stream=True, stream_options={"include_usage": True})

    answer = post(start_gateway(), body)
    *chunks, usage, end = events(answer)

    assert answer.headers["connection"] == "close"
    deltas = [json.loads(chunk)["choices"][0]["delta"] for chunk in chunks]
    text = "".join(delta.get("content", "") for delta in deltas)
    assert text == "a\u2028b c "
    assert json.loads(usage)["usage"]["completion_tokens"] == 2
    assert end == "[DONE]"


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        (ask(top_k=5), (400, "invalid_request")),
        (ask(n=2), (400, "invalid_request")),
        (ask(n=True), (400, "invalid_request")),
        (ask(max_tokens=5, max_completion_tokens=5), (400, "invalid_request")),
        (ask(max_tokens=0), (400, "invalid_request")),
        (ask(messages=()), (400, "invalid_request")),
        (ask(model="another"), (404, "model_not_found")),
        (ask(max_tokens=21), (400, "answer_too_long")),
        (ask("word " * 50), (400, "context_length_exceeded")),
        (ask("word " * 41, max_tokens=10), (400, "context_length_exceeded")),
        (ask("x" * 2000), (413, "request_too_large")),
    ],
)
@pytest.mark.parametrize("mode", MODES)
def test_a_request_over_a_limit_never_reaches_the_model(
    start_gateway: StartGateway,
    model: httpx2.Client,
    body: Json,
    refusal: tuple[int, str],
    mode: Json,
) -> None:
    response = post(start_gateway(), body | mode)

    assert (response.status_code, error_code(response)) == refusal
    assert chat_calls(model) == []


def test_too_many_stop_texts_are_refused_with_the_limit(
    start_gateway: StartGateway,
) -> None:
    error = post(start_gateway(), ask(stop=["x"] * 5)).json()["error"]

    assert (error["code"], error["param"]) == ("invalid_request", "stop")
    assert "at most 4 items" in error["message"]
    assert error["message"].endswith("not 5")


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"[]",
        b'{"model": "\xff"}',
        json.dumps(ask(stream_options={"include_usage": True})).encode(),
    ],
)
def test_a_body_that_is_no_request_is_refused(
    start_gateway: StartGateway,
    content: bytes,
) -> None:
    response = start_gateway().post("/v1/chat/completions", content=content)

    assert response.status_code == 400
    assert error_code(response) == "invalid_request"


@pytest.mark.parametrize(
    ("words", "settings", "expected"),
    [(3, {}, 20), (45, {}, 5), (45, {"max_tokens": 5}, 5), (3, {"max_tokens": 20}, 20)],
)
def test_the_model_gets_the_longest_allowed_answer(
    start_gateway: StartGateway,
    model: httpx2.Client,
    words: int,
    settings: Json,
    expected: int,
) -> None:
    response = post(start_gateway(), ask(" ".join(["word"] * words), **settings))

    assert response.status_code == 200
    [call] = chat_calls(model)
    assert call["body"]["max_completion_tokens"] == expected


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("from_model", "status", "code"),
    [
        (400, 400, "refused_by_model"),
        (401, 502, "model_unavailable"),
        (404, 502, "model_unavailable"),
        (500, 502, "model_unavailable"),
        (504, 504, "model_timeout"),
    ],
)
def test_an_error_from_the_model_gets_the_gateways_own_words(
    start_gateway: StartGateway,
    mode: Json,
    from_model: int,
    status: int,
    code: str,
) -> None:
    body = ask(f"status {from_model} {PROMPT_MARKER}", **mode)

    response = post(start_gateway(), body)

    assert response.status_code == status
    assert error_code(response) == code
    assert PROMPT_MARKER not in response.text


@pytest.mark.parametrize("mode", MODES)
def test_a_model_that_is_down_gives_502(
    start_gateway: StartGateway,
    closed_url: str,
    mode: Json,
) -> None:
    response = post(start_gateway(model_url=closed_url), ask(**mode))

    assert response.status_code == 502
    assert error_code(response) == "model_unavailable"


@pytest.mark.parametrize(
    ("content", "mode"),
    [("wait", WHOLE), ("wait", STREAM), ("stall", WHOLE)],
)
def test_a_slow_model_gives_504_and_its_call_is_closed(
    start_gateway: StartGateway,
    model: httpx2.Client,
    content: str,
    mode: Json,
) -> None:
    response = post(start_gateway(max_seconds="1"), ask(content, **mode))

    assert response.status_code == 504
    assert error_code(response) == "model_timeout"
    wait_for_open_calls(model, 0)


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("stall", "model_timeout"),
        ("crash", "model_unavailable"),
        ("cut", "model_unavailable"),
    ],
)
def test_a_stream_that_breaks_ends_with_an_error(
    start_gateway: StartGateway,
    model: httpx2.Client,
    content: str,
    code: str,
) -> None:
    response = post(start_gateway(max_seconds="1"), ask(content, stream=True))

    assert response.status_code == 200
    first, last = events(response)
    assert json.loads(first)["choices"][0]["delta"]["role"] == "assistant"
    assert json.loads(last)["error"]["code"] == code
    wait_for_open_calls(model, 0)


@pytest.mark.parametrize("content", ["crash", "cut"])
def test_an_answer_that_breaks_gives_502(
    start_gateway: StartGateway,
    content: str,
) -> None:
    response = post(start_gateway(), ask(content))

    assert response.status_code == 502
    assert error_code(response) == "model_unavailable"


@pytest.mark.parametrize(
    ("content", "mode"),
    [("wait", WHOLE), ("wait", STREAM), ("stall", STREAM)],
)
def test_a_client_that_hangs_up_closes_the_call_to_the_model(
    start_gateway: StartGateway,
    model: httpx2.Client,
    store: StandInStore,
    content: str,
    mode: Json,
) -> None:
    with open_chat(start_gateway(), ask(content, **mode)):
        wait_for_open_calls(model, 1)

    wait_for_open_calls(model, 0)
    deadline = time.monotonic() + 10
    while not store.settled:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    [(_, settlement)] = store.settled
    assert (settlement.outcome, settlement.usage) == ("hung_up", None)


def test_a_body_that_never_arrives_gives_408(start_gateway: StartGateway) -> None:
    with open_chat(start_gateway(max_seconds="1"), ask(), missing_bytes=9) as client:
        status_line = client.makefile("rb").readline()

    assert status_line.split()[1] == b"408"


CUT_OFF = (
    '{"choices": [{"message": {"content": "one"}, "finish_reason": "abort"}],'
    ' "usage": {"prompt_tokens": 3, "completion_tokens": 4}}'
)


@pytest.mark.parametrize(
    ("content", "mode", "settled"),
    [
        ("one two", WHOLE, ("complete", Tokens(2, 2))),
        ("one two", STREAM, ("complete", Tokens(2, 2))),
        ("unreported", WHOLE, ("complete", None)),
        ("unreported", STREAM, ("complete", None)),
        ("miscounted", WHOLE, ("complete", None)),
        ("miscounted", STREAM, ("complete", None)),
        ("error", STREAM, ("failed", None)),
        ("crash", WHOLE, ("failed", None)),
        ("cut", STREAM, ("failed", None)),
        (f"raw {CUT_OFF}", WHOLE, ("failed", Tokens(3, 4))),
        ("reports 3 9", WHOLE, ("complete", Tokens(3, 9))),
        ("reports 3 9", STREAM, ("complete", Tokens(3, 9))),
        ("reports 3 10", WHOLE, ("complete", None)),
        ("reports 3 10", STREAM, ("complete", None)),
        ("reports 4 0", WHOLE, ("complete", None)),
        ("reports 4 0", STREAM, ("complete", None)),
        ("reports 2147483647 2147483647", WHOLE, ("complete", None)),
        ("reports 2147483647 2147483647", STREAM, ("complete", None)),
        ("status 400", WHOLE, ("failed", None)),
        ("status 504", WHOLE, ("timed_out", None)),
        ("wait", WHOLE, ("timed_out", None)),
        ("stall", STREAM, ("timed_out", None)),
    ],
)
def test_a_request_is_reserved_and_settled_once(
    start_gateway: StartGateway,
    store: StandInStore,
    content: str,
    mode: Json,
    settled: tuple[str, Tokens | None],
) -> None:
    post(start_gateway(max_seconds="1"), ask(content, max_tokens=9, **mode))

    words = len(content.split())
    assert list(store.reserved.values()) == [Tokens(words, 9)]
    [(reservation, settlement)] = store.settled
    assert reservation in store.reserved
    assert (settlement.outcome, settlement.usage) == settled
    has_begun = settlement.seconds_to_first_byte is not None
    assert has_begun == (settled[0] == "complete" or mode is STREAM)
    assert (settlement.seconds_to_first_byte or 0) <= settlement.seconds_total < 10


def test_only_a_client_that_asks_for_usage_gets_it_in_a_stream(
    start_gateway: StartGateway,
    model: httpx2.Client,
) -> None:
    options: list[Json] = [
        {},
        {"stream_options": {}},
        {"stream_options": {"include_usage": False}},
        {"stream_options": {"include_usage": True}},
    ]
    answers = [
        events(post(start_gateway(), ask("one", stream=True, **each)))
        for each in options
    ]

    assert [sum("usage" in event for event in each) for each in answers] == [0, 0, 0, 1]
    assert [each[-1] for each in answers] == ["[DONE]"] * 4
    assert [len(each) for each in answers] == [4, 4, 4, 5]
    assert [call["body"]["stream_options"] for call in chat_calls(model)] == [
        {"include_usage": True},
    ] * 4


@pytest.mark.parametrize(
    ("refusal", "answer"),
    [
        (
            QuotaReachedError("tokens_per_day", "used up", 42),
            (429, "tokens_per_day_reached", "42"),
        ),
        (OverWholeQuotaError("too much"), (400, "over_whole_quota", None)),
        (KeyRevokedError(), (401, "invalid_api_key", None)),
        (PlatformFullError(), (503, "platform_full", "5")),
        (DatabaseDownError("TimeoutError"), (503, "quotas_unavailable", None)),
    ],
)
def test_a_request_without_a_reservation_never_reaches_the_model(
    start_gateway: StartGateway,
    store: StandInStore,
    model: httpx2.Client,
    refusal: Exception,
    answer: tuple[int, str, str | None],
) -> None:
    store.refusal = refusal

    response = post(start_gateway(), ask())

    retry_after = response.headers.get("retry-after")
    assert (response.status_code, error_code(response), retry_after) == answer
    assert chat_calls(model) == []
    assert store.settled == []


@pytest.mark.parametrize(
    ("usage", "refusal"),
    [
        (
            Usage(30, 0, 42, 0),
            (
                "requests_per_minute_reached",
                "30",
                "the team may start 60 requests per minute",
            ),
        ),
        (
            Usage(30, 99_990, 42, 100),
            (
                "tokens_per_day_reached",
                "42",
                "99990 are used or reserved and the request needs at least 11",
            ),
        ),
        (
            Usage(None, 0, 42, 100),
            (
                "concurrent_requests_reached",
                "5",
                "the team may have 100 chats at once, running or waiting",
            ),
        ),
    ],
)
def test_a_team_with_nothing_left_is_refused_before_its_chat_is_counted(
    start_gateway: StartGateway,
    store: StandInStore,
    model: httpx2.Client,
    usage: Usage,
    refusal: tuple[str, str, str],
) -> None:
    code, retry_after, message = refusal
    store.usage = usage

    response = post(start_gateway(), ask(max_tokens=10))

    assert response.status_code == 429
    assert error_code(response) == code
    assert response.headers["retry-after"] == retry_after
    assert f"{message}, try again" in response.json()["error"]["message"]
    assert model.get("/calls").json()["counted"] == 0


@pytest.mark.parametrize("key", [CLIENT_KEY, "unknown-key"])
def test_an_answer_before_the_body_has_come_leaves_none_of_it_in_memory(
    start_gateway: StartGateway,
    key: str,
) -> None:
    gateway = start_gateway()
    port = gateway.base_url.port or 0
    body = b"x" * 60_000
    with socket.create_connection(("127.0.0.1", port)) as client:
        client.sendall(
            b"POST /v1/no-such-path HTTP/1.1\r\nHost: gateway\r\n"
            b"Authorization: Bearer %s\r\nContent-Length: 60001\r\n\r\n%s"
            % (key.encode(), body),
        )
        status_line = client.makefile("rb").readline()
        sender = client.getsockname()
        [held] = [
            bytes(each.body)
            for each in gc.get_objects()
            if isinstance(each, RequestResponseCycle)
            and each.scope["client"] == sender
        ]

    assert status_line.split()[1] == (b"404" if key == CLIENT_KEY else b"401")
    assert held == b""


def test_no_more_chats_of_a_team_wait_to_be_counted_than_it_may_have_at_once(
    start_gateway: StartGateway,
    store: StandInStore,
    model: httpx2.Client,
) -> None:
    store.limits = store.limits._replace(concurrent_requests=2)

    with ThreadPoolExecutor(20) as threads:
        asked = [
            threads.submit(post, start_gateway(), ask("uncounted")) for _ in range(20)
        ]
        refused = [each.result() for each in islice(as_completed(asked, 10), 18)]
        wait_for_open_calls(model, 2)
        counted = model.get("/calls").json()["counted"]
        model.post("/release")

    assert counted == 2
    assert {error_code(each) for each in refused} == {"concurrent_requests_reached"}
    assert {each.json()["error"]["message"] for each in refused} == {
        (
            "2 chats of the team are still on their way in at this gateway, "
            "and it takes no more at once, try again in 5 seconds"
        ),
    }
    assert sorted(each.result().status_code for each in asked) == [200] * 2 + [429] * 18
    assert post(start_gateway(), ask()).status_code == 200


def test_a_chat_that_is_counted_again_keeps_its_place_among_those_of_its_team(
    stage: Stage,
) -> None:
    gateway, store, model = stage.measured.gateway, stage.store, stage.model
    store.limits = store.limits._replace(concurrent_requests=1)
    store.refusal = ReleaseChangedError()

    with ThreadPoolExecutor(1) as threads:
        first = threads.submit(post, gateway, ask())
        wait_until(lambda: store.tries > 0)
        stage.shift(100)
        wait_for_open_calls(model, 1)
        counted = model.get("/calls").json()["counted"]
        second = post(gateway, ask())
        store.refusal = None
        stage.go_on()

    assert (second.status_code, error_code(second)) == (
        429,
        "concurrent_requests_reached",
    )
    assert model.get("/calls").json()["counted"] == counted
    assert first.result().status_code == 200
    store.slots.clear()
    assert post(gateway, ask()).status_code == 200


@pytest.mark.parametrize("is_full", [True, False])
def test_a_late_answer_from_the_database_misses_no_chat_of_the_gateway(
    start_gateway: StartGateway,
    store: StandInStore,
    model: httpx2.Client,
    *,
    is_full: bool,
) -> None:
    gateway = start_gateway()
    store.limits = store.limits._replace(concurrent_requests=2)

    with ThreadPoolExecutor(1) as threads, open_chat(gateway, ask("wait")):
        wait_for_open_calls(model, 1)
        store.release = Release(ACTIVE, fake_model.CANDIDATE, 100)
        store.is_full = is_full
        model.put(f"/hanging-version/{fake_model.CANDIDATE}")
        with open_chat(gateway, ask("wait")):
            wait_for_open_calls(model, 2)
            store.late = 3
            third = threads.submit(post, gateway, ask())
            wait_until(lambda: store.standings == 3)
            model.post("/release")
            wait_until(lambda: store.tries > 1)
            store.late, store.is_full = 0, False
            assert third.result().status_code == 429
            assert "2 chats at once" in third.result().json()["error"]["message"]


@pytest.mark.parametrize("changes", [{}, {"max_answer_tokens": "19"}])
def test_chats_that_never_overlap_do_not_fill_the_limit_of_a_team_together(
    start_gateway: StartGateway,
    store: StandInStore,
    model: httpx2.Client,
    changes: dict[str, str],
) -> None:
    gateway, first_gateway = start_gateway(), start_gateway(**changes)
    store.limits = store.limits._replace(concurrent_requests=2)
    store.late = 2

    with ThreadPoolExecutor(1) as threads:
        with open_chat(first_gateway, ask("wait")):
            wait_for_open_calls(model, 1)
            asked = threads.submit(post, gateway, ask())
            wait_until(lambda: store.standings == 2)
        wait_until(lambda: not store.slots)
        with open_chat(gateway, ask("wait")):
            wait_for_open_calls(model, 1)
            store.late = 0
            assert asked.result().status_code == 200


@pytest.mark.parametrize(
    ("chat", "kept"),
    [
        (("one", 200), 0),
        (("crash", 200), 0),
        (("status 503", 200), 0),
        (("linger", 200), 1),
        (("one", 404), 1),
        (("one", 500), 1),
    ],
)
def test_a_slot_is_free_only_when_the_model_server_says_that_the_chat_ended(
    start_gateway: StartGateway,
    store: StandInStore,
    model: httpx2.Client,
    chat: tuple[str, int],
    kept: int,
) -> None:
    content, status_of_generations = chat
    model.put(f"/status-of-generations/{status_of_generations}")

    post(start_gateway(max_seconds="1"), ask(content, stream=True))

    assert len(store.slots) == kept
    [call] = chat_calls(model)
    assert call["headers"]["generation-id"] == str(*store.reserved)


@pytest.mark.parametrize(
    ("content", "last_event"),
    [
        ("one two", "data: [DONE]"),
        ("error two", 'data: {"error": {"message": "made-up error"}}'),
        ("crash two", 'data: {"error": {"message": "the model server did not'),
    ],
)
@pytest.mark.usefixtures("model")
def test_the_event_that_ends_a_stream_comes_when_the_slot_is_free(
    start_gateway: StartGateway,
    store: StandInStore,
    content: str,
    last_event: str,
) -> None:
    store.settling_seconds = 0.3
    body = ask(content, stream=True, stream_options={"include_usage": True})

    with start_gateway().stream("POST", "/v1/chat/completions", json=body) as answer:
        lines = answer.iter_lines()
        assert '"content": ""' in next(lines)
        assert len(store.slots) == 1
        assert any(line.startswith(last_event) for line in lines)
        assert store.slots == []


def test_a_request_that_is_refused_before_its_quota_is_not_reserved(
    start_gateway: StartGateway,
    store: StandInStore,
) -> None:
    gateway = start_gateway()
    bodies = [ask(top_k=5), ask(model="another"), ask("word " * 50), ask("x" * 2000)]

    assert [post(gateway, body).status_code for body in bodies] == [400, 404, 400, 413]
    assert store.reserved == {}


@pytest.mark.parametrize("mode", MODES)
def test_an_answer_comes_whole_when_it_cannot_be_settled(
    start_gateway: StartGateway,
    store: StandInStore,
    mode: Json,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store.settling_error = DatabaseDownError("ConnectionRefusedError")

    response = post(start_gateway(), ask(**mode))

    assert response.status_code == 200
    assert "charged in full: ConnectionRefusedError" in caplog.text


def test_old_slots_are_freed_after_an_error_that_nobody_expected(
    model: httpx2.Client,
) -> None:
    old = uuid4()
    errors = [asyncpg.InternalClientError("made-up state"), ValueError("made up")]
    freed: list[UUID] = []

    async def free_slots() -> None:
        is_freed = asyncio.Event()

        class OldSlots:
            async def find_old_slots(self) -> list[UUID]:
                if errors:
                    raise errors.pop()
                return [old]

            async def free_slot(self, reservation: UUID) -> None:
                freed.append(reservation)
                is_freed.set()

        slots = Slots(ModelServer(str(model.base_url), fake_model.KEY), OldSlots())
        async with slots.model.client, asyncio.timeout(5):
            freeing = asyncio.create_task(repeat(slots.free_old, "free old slots", 0))
            await is_freed.wait()
            freeing.cancel()

    asyncio.run(free_slots())

    assert freed[0] == old


def test_the_log_has_no_prompt_answer_or_key(
    start_gateway: StartGateway,
    closed_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    gateway = start_gateway(max_seconds="1")
    for content in ("", "status 400", "status 500", "stall", "crash", "cut"):
        for mode in MODES:
            post(gateway, ask(f"{content} {PROMPT_MARKER}", **mode))
    post(gateway, ask(PROMPT_MARKER, top_k=5))
    post(start_gateway(model_url=closed_url), ask(PROMPT_MARKER))
    for key in ("unknown-key", UNCHECKED_KEY):
        gateway.get("/v1/models", headers={"Authorization": f"Bearer {key}"})

    assert "/v1/chat/completions" in caplog.text
    assert "ConnectionRefusedError" in caplog.text
    secrets = (PROMPT_MARKER, CLIENT_KEY, fake_model.KEY, "unknown-key", UNCHECKED_KEY)
    for secret in secrets:
        assert secret not in caplog.text


def log_of_a_request(
    caplog: pytest.LogCaptureFixture,
    port: int,
    asked: str,
) -> str:
    caplog.set_level(logging.INFO)
    head = f"{asked} HTTP/1.1\r\nHost: gateway\r\nX-Forwarded-For: \x1b[2J10.1.2.3"
    with socket.create_connection(("127.0.0.1", port)) as client:
        client.sendall(f"{head}\r\n\r\n".encode())
        client.recv(1)
        host, own_port = client.getsockname()
    [line] = [each for each in caplog.records if each.name == "uvicorn.access"]
    assert line.getMessage().startswith(f"{host}:{own_port} - ")
    return line.getMessage()


@pytest.mark.parametrize(
    "asked_and_logged",
    [
        ("GET {path}", "GET {path}"),
        (f"GET {{path}}?api_key={CLIENT_KEY}", "GET {path}"),
        (f"GET {{path}}/{CLIENT_KEY}", "GET other"),
        (f"GET /{CLIENT_KEY}{{path}}", "GET other"),
        (f"GET http://{CLIENT_KEY}{{path}}", "GET other"),
        (f"{CLIENT_KEY} {{path}}", "other {path}"),
    ],
)
@pytest.mark.parametrize("path", ["/v1/models", "/orders"])
def test_the_access_log_has_only_paths_and_methods_that_exist(
    start_gateway: StartGateway,
    orders_port: str,
    caplog: pytest.LogCaptureFixture,
    path: str,
    asked_and_logged: tuple[str, str],
) -> None:
    gateway = start_gateway(orders_port=orders_port, supervisor_key=SUPERVISOR_KEY)
    port = int(orders_port) if path == "/orders" else gateway.base_url.port or 0
    asked, logged = (each.format(path=path) for each in asked_and_logged)

    line = log_of_a_request(caplog, port, asked)

    assert f' - "{logged} HTTP/1.1" ' in line


def documented_command(text: str) -> list[str]:
    [line] = re.findall(r"uv run (uvicorn .*gateway\.app:create_app .*) &", text)
    return shlex.split(line)


def image_command(text: str) -> list[str]:
    [line] = re.findall(r"^CMD (.*)$", text, re.MULTILINE)
    return json.loads(line)


@pytest.mark.parametrize(
    ("file", "read"),
    [("docs/reference.md", documented_command), ("Dockerfile", image_command)],
)
def test_the_gateway_is_started_so_that_the_log_shows_who_really_asked(
    caplog: pytest.LogCaptureFixture,
    file: str,
    read: Callable[[str], list[str]],
) -> None:
    [_, *options] = read((ROOT / file).read_text(encoding="utf-8"))
    started_with = main.make_context("uvicorn", options).params

    with serve(
        fake_model.create_app(),
        proxy_headers=started_with["proxy_headers"],
    ) as url:
        line = log_of_a_request(caplog, httpx2.URL(url).port or 0, "GET /calls")

    assert line.endswith('"GET /calls HTTP/1.1" 200')


def label_values(rules: str, name: str) -> set[tuple[str, str]]:
    found = re.findall(name + r'\{(\w+)=~?"([^"]+)"', rules)
    return {(label, value) for label, group in found for value in group.split("|")}


class MeasuredGateway:
    def __init__(self, gateway: httpx2.Client, port: str) -> None:
        self.gateway = gateway
        self.url = f"http://127.0.0.1:{port}/metrics"
        self.before = self.samples()

    def text(self) -> str:
        response = httpx2.get(self.url, trust_env=False)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain; version=")
        return response.text

    def samples(self) -> dict[str, float]:
        lines = [line for line in self.text().splitlines() if line[0] != "#"]
        return {name: float(value) for name, value in (x.rsplit(" ", 1) for x in lines)}

    def new(self) -> dict[str, float]:
        after = self.samples()
        late = [x for x in after.keys() - self.before.keys() if "llm_gateway_" in x]
        assert late == [], "rate misses what a series counts before it is read"
        return {
            name.removeprefix("llm_gateway_"): value - self.before.get(name, 0)
            for name, value in after.items()
            if value != self.before.get(name, 0)
        }

    def new_counts(self) -> dict[str, float]:
        return {
            name.replace(f'version="{ACTIVE}"', "").replace("{}", ""): value
            for name, value in self.new().items()
            if "_bucket{" not in name and "_sum{" not in name
        }

    def wait_for_ends(self, ends: dict[str, float]) -> None:
        def found() -> dict[str, float]:
            kinds = ("requests_total", "chat_seconds_count")
            return {k: v for k, v in self.new().items() if k.startswith(kinds)}

        deadline = time.monotonic() + 10
        while (now := found()) != ends:
            assert time.monotonic() < deadline, now
            time.sleep(0.02)

    def wait_for_counts(self, counts: dict[str, float]) -> None:
        deadline = time.monotonic() + 10
        while (found := self.new_counts()) != counts:
            assert time.monotonic() < deadline, found
            time.sleep(0.02)


def free_port() -> str:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return str(listener.getsockname()[1])


@pytest.fixture(scope="module")
def metrics_port() -> str:
    return free_port()


@pytest.fixture(scope="module")
def orders_port() -> str:
    return free_port()


@pytest.fixture
def measured(
    start_gateway: StartGateway,
    store: StandInStore,
    metrics_port: str,
) -> MeasuredGateway:
    assert store.settled == []
    gateway = start_gateway(max_seconds="1", metrics_port=metrics_port)
    return MeasuredGateway(gateway, metrics_port)


def request_count(
    status: str,
    result: str,
    path: str = "/v1/chat/completions",
) -> dict[str, float]:
    return {f'requests_total{{path="{path}",result="{result}",status="{status}"}}': 1}


def chat_count(outcome: str) -> dict[str, float]:
    return {f'chat_seconds_count{{outcome="{outcome}",}}': 1}


def token_counts(prompt: int, answer: int) -> dict[str, float]:
    return {
        'tokens_total{kind="prompt",}': prompt,
        'tokens_total{kind="answer",}': answer,
    }


def test_a_gateway_without_requests_shows_every_count_at_zero(
    start_gateway: StartGateway,
) -> None:
    port = free_port()
    shown = MeasuredGateway(start_gateway(metrics_port=port), port).before

    faults = {code for code in ErrorCode if code.status.is_server_error}
    for read in (ALERTS.read_text(), DASHBOARD.read_text().replace('\\"', '"')):
        results = label_values(read, "llm_gateway_requests_total")
        assert results == {("result", name) for name in ("complete", *faults)}
        for name in set(re.findall(r"llm_(?:gateway|platform)_\w+", read)):
            assert any(found.startswith(name) for found in shown), name
    for path in ("/v1/models", "/v1/chat/completions", "other"):
        for code in ErrorCode:
            (request,) = request_count(str(code.status), code, path)
            assert f"llm_gateway_{request}" in shown
    assert {v for k, v in shown.items() if k.startswith("llm_gateway_")} == {0}


def first_text(outcome: str) -> dict[str, float]:
    return {f'first_text_seconds_count{{outcome="{outcome}",}}': 1}


COMPLETE = request_count("200", "complete") | chat_count("complete")
BROKEN = request_count("200", "model_unavailable") | chat_count("failed")


@pytest.mark.parametrize(
    ("body", "counts"),
    [
        (ask("one two three", max_tokens=2), COMPLETE | token_counts(3, 2)),
        (
            ask("one two", stream=True),
            COMPLETE | token_counts(2, 2) | first_text("complete"),
        ),
        (ask("unreported"), COMPLETE),
        (ask("error", stream=True), BROKEN | first_text("failed")),
        (ask("crash", stream=True), BROKEN),
        (
            ask("stall", stream=True),
            request_count("200", "model_timeout") | chat_count("timed_out"),
        ),
        (ask("wait"), request_count("504", "model_timeout") | chat_count("timed_out")),
        (ask("cut"), request_count("502", "model_unavailable") | chat_count("failed")),
        (ask("status 400"), request_count("400", "refused_by_model")),
        (ask(top_k=5), request_count("400", "invalid_request")),
        (ask("x" * 2000), request_count("413", "request_too_large")),
    ],
)
def test_each_chat_is_counted_once_by_how_it_ended(
    measured: MeasuredGateway,
    body: Json,
    counts: dict[str, float],
) -> None:
    post(measured.gateway, body)

    assert measured.new_counts() == counts


@pytest.mark.parametrize(
    ("refusal", "status", "result"),
    [
        (
            QuotaReachedError("tokens_per_day", "used up", 42),
            "429",
            "tokens_per_day_reached",
        ),
        (KeyRevokedError(), "401", "invalid_api_key"),
        (PlatformFullError(), "503", "platform_full"),
        (DatabaseDownError("TimeoutError"), "503", "quotas_unavailable"),
        (RuntimeError("made up"), "500", "internal_error"),
    ],
)
def test_a_chat_that_gets_no_slot_is_counted_only_as_a_request(
    measured: MeasuredGateway,
    store: StandInStore,
    refusal: Exception,
    status: str,
    result: str,
) -> None:
    store.refusal = refusal

    post(measured.gateway, ask())

    assert measured.new_counts() == request_count(status, result)


class Stage(NamedTuple):
    measured: MeasuredGateway
    store: StandInStore
    model: httpx2.Client

    def shift(self, share: int) -> None:
        self.store.release = Release(ACTIVE, fake_model.CANDIDATE, share)

    def go_on(self) -> None:
        self.store.is_stuck = False
        self.store.is_full = False
        self.model.post("/release")


@pytest.fixture
def stage(
    start_gateway: StartGateway,
    metrics_port: str,
    model: httpx2.Client,
    store: StandInStore,
    monkeypatch: pytest.MonkeyPatch,
) -> Stage:
    monkeypatch.setattr(completions, "KEEP_SECONDS", 0.05)
    store.release = Release(ACTIVE, fake_model.CANDIDATE, 0)
    model.put(f"/hanging-version/{fake_model.CANDIDATE}")
    gateway = start_gateway(max_seconds="1", metrics_port=metrics_port)
    return Stage(MeasuredGateway(gateway, metrics_port), store, model)


def wait_until(is_so: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not is_so():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@contextmanager
def chat_in_state(stage: Stage, state: str) -> Generator[socket.socket]:
    store = stage.store
    is_queued = state in {"waiting", "choosing again", "counting again"}
    store.is_full = is_queued
    store.is_stuck = state == "choosing"
    stage.shift(100 if state == "counting" else 0)
    content = "hold" if state == "asking" else "one two"
    with open_chat(stage.measured.gateway, ask(content)) as client:
        client.settimeout(10)
        if is_queued:
            wait_until(lambda: store.tries > 0)
        if state.endswith("again"):
            store.is_stuck = state == "choosing again"
            stage.shift(100)
        if state.startswith("choosing"):
            wait_until(lambda: store.choosing == 1)
        elif state != "waiting":
            wait_for_open_calls(stage.model, 1)
        if state == "counting again":
            wait_until(lambda: len(store.kept) > 1)
        yield client


def meet(stage: Stage, state: str, event: str) -> None:
    down = DatabaseDownError("TimeoutError")
    match event:
        case "goes on":
            stage.go_on()
        case "fails" if state.startswith("counting"):
            stage.model.put(f"/stopped-version/{fake_model.CANDIDATE}")
            stage.go_on()
        case "fails":
            stage.store.finding_error = stage.store.refusal = down
            stage.go_on()
        case "row changes" if state.startswith("counting"):
            stage.shift(0)
            stage.store.is_full = False
        case "row changes":
            stage.shift(100)
            stage.go_on()
        case "row changes to a version that is down":
            stage.model.put(f"/stopped-version/{ACTIVE}")
            stage.shift(0)
        case _:
            pass


DONE = ("200", "complete")
LATE = ("504", "model_timeout")
FULL = ("503", "platform_full")
NO_DATABASE = ("503", "quotas_unavailable")
LEFT = ("none", "hung_up")
NEXT = fake_model.CANDIDATE


@pytest.mark.parametrize(
    ("state", "event", "end"),
    [
        ("choosing", "goes on", (DONE, (ACTIVE, "complete"), True)),
        ("choosing", "fails", (NO_DATABASE, None, False)),
        ("choosing", "hangs", (NO_DATABASE, None, False)),
        ("choosing", "client leaves", (LEFT, None, False)),
        ("counting", "goes on", (DONE, (NEXT, "complete"), True)),
        ("counting", "fails", (DONE, (ACTIVE, "complete"), True)),
        ("counting", "hangs", (LATE, (NEXT, "timed_out"), False)),
        ("counting", "client leaves", (LEFT, (NEXT, "hung_up"), False)),
        ("counting", "row changes", (DONE, (ACTIVE, "complete"), True)),
        ("waiting", "goes on", (DONE, (ACTIVE, "complete"), True)),
        ("waiting", "fails", (NO_DATABASE, None, False)),
        ("waiting", "hangs", (FULL, None, True)),
        ("waiting", "client leaves", (LEFT, None, True)),
        ("waiting", "row changes", (DONE, (NEXT, "complete"), True)),
        ("choosing again", "goes on", (DONE, (NEXT, "complete"), True)),
        ("choosing again", "fails", (NO_DATABASE, None, False)),
        ("choosing again", "hangs", (FULL, None, True)),
        ("choosing again", "client leaves", (LEFT, None, True)),
        ("counting again", "goes on", (DONE, (NEXT, "complete"), True)),
        ("counting again", "fails", (DONE, (ACTIVE, "complete"), True)),
        ("counting again", "hangs", (LATE, (NEXT, "timed_out"), True)),
        ("counting again", "client leaves", (LEFT, (NEXT, "hung_up"), True)),
        ("counting again", "row changes", (DONE, (ACTIVE, "complete"), True)),
        (
            "counting again",
            "row changes to a version that is down",
            (("502", "model_unavailable"), (ACTIVE, "failed"), True),
        ),
        ("asking", "goes on", (DONE, (ACTIVE, "complete"), True)),
        ("asking", "hangs", (LATE, (ACTIVE, "timed_out"), True)),
        ("asking", "client leaves", (LEFT, (ACTIVE, "hung_up"), True)),
        ("asking", "row changes", (DONE, (ACTIVE, "complete"), True)),
    ],
)
def test_the_state_of_a_chat_decides_how_it_ends(
    stage: Stage,
    state: str,
    event: str,
    end: tuple[tuple[str, str], tuple[str, str] | None, bool],
) -> None:
    (status, result), counted_for, gives_back_its_place = end

    with chat_in_state(stage, state) as client:
        meet(stage, state, event)
        if event != "client leaves":
            assert client.recv(1)
    wait_until(lambda: stage.store.choosing == 0)
    wait_for_open_calls(stage.model, 0)
    stage.go_on()

    version, outcome = counted_for or ("", "")
    chat = f'chat_seconds_count{{outcome="{outcome}",version="{version}"}}'
    stage.measured.wait_for_ends(
        request_count(status, result) | ({chat: 1} if counted_for else {}),
    )
    assert len(stage.store.settled) == gives_back_its_place


TEXT = '{"choices": [{"delta": {"content": "one"}}]}'
ENDED = '{"choices": [{"delta": {}, "finish_reason": "stop"}]}'
ENDED_ANOTHER = '{"choices": [{"index": 1, "delta": {}, "finish_reason": "stop"}]}'
WHOLE_TEXT = '{"message": {"content": "one"}, "finish_reason": "stop"}'


def as_stream(*events: str) -> str:
    return "".join(f"data: {event}\n\n" for event in events)


@pytest.mark.parametrize(
    ("answer", "mode"),
    [
        ("made-up text", WHOLE),
        ("{}", WHOLE),
        ("[]", WHOLE),
        ('{"error": {"message": "made-up error"}}', WHOLE),
        ('{"choices": []}', WHOLE),
        ('{"choices": [{}]}', WHOLE),
        ('{"choices": [{"message": {"content": "one"}}]}', WHOLE),
        (f'{{"choices": [{WHOLE_TEXT.replace("stop", "error")}]}}', WHOLE),
        (f'{{"choices": [{WHOLE_TEXT.replace('"one"', "null")}]}}', WHOLE),
        (f'{{"choices": [{WHOLE_TEXT}], "error": {{}}}}', WHOLE),
        ("{}", STREAM),
        (as_stream("[DONE]"), STREAM),
        (as_stream("{}", "[DONE]"), STREAM),
        (as_stream(TEXT, "[DONE]"), STREAM),
        (as_stream(TEXT, '{"choices": [{"del', ENDED, "[DONE]"), STREAM),
        (as_stream(TEXT, "[]", ENDED, "[DONE]"), STREAM),
        (as_stream(TEXT, '{"choices": [{}]}', ENDED, "[DONE]"), STREAM),
        (as_stream(TEXT, ENDED.replace("stop", "error"), "[DONE]"), STREAM),
        (as_stream(TEXT, ENDED_ANOTHER, "[DONE]"), STREAM),
    ],
)
def test_an_answer_with_status_200_and_no_whole_chat_in_it_has_failed(
    measured: MeasuredGateway,
    answer: str,
    mode: Json,
) -> None:
    response = post(measured.gateway, ask(f"raw {answer}", **mode))

    if response.status_code == 200:
        *_, last = events(response)
        assert json.loads(last)["error"]["code"] == "model_unavailable"
    else:
        assert response.status_code == 502
        assert error_code(response) == "model_unavailable"
    counted = {k: v for k, v in measured.new_counts().items() if k.startswith("chat")}
    assert counted == chat_count("failed")


@pytest.mark.parametrize(
    ("answer", "mode"),
    [
        (f'{{"choices": [{WHOLE_TEXT}]}}', WHOLE),
        (f'{{"choices": [{WHOLE_TEXT.replace("stop", "length")}]}}', WHOLE),
        (f'{{"choices": [{WHOLE_TEXT.replace("one", "")}]}}', WHOLE),
        (f": ping\n\n{as_stream(TEXT, ENDED, '[DONE]')}", STREAM),
        (as_stream(ENDED, '{"choices": [], "usage": {}}', "[DONE]"), STREAM),
    ],
)
def test_a_whole_answer_in_another_form_is_complete(
    measured: MeasuredGateway,
    answer: str,
    mode: Json,
) -> None:
    assert post(measured.gateway, ask(f"raw {answer}", **mode)).status_code == 200

    counted = {k: v for k, v in measured.new_counts().items() if k.startswith("chat")}
    assert counted == chat_count("complete")


@pytest.mark.parametrize(
    "count",
    ["true", "-1", '"5"', "5.5", "5.0", "null", "1e999", "2147483648"],
)
def test_a_token_count_that_is_no_whole_number_is_an_error_from_the_model(
    start_gateway: StartGateway,
    store: StandInStore,
    count: str,
) -> None:
    good = post(start_gateway(), ask('count {"count": 5}', max_tokens=9))
    response = post(start_gateway(), ask(f'count {{"count": {count}}}'))

    assert good.status_code == 200
    assert response.status_code == 502
    assert error_code(response) == "model_unavailable"
    assert list(store.reserved.values()) == [Tokens(5, 9)]


@pytest.mark.parametrize(
    ("content", "end", "counted_for"),
    [("one", DONE, "complete"), ("wait", LATE, None)],
)
def test_the_time_of_a_slow_upload_does_not_count_for_the_version(
    measured: MeasuredGateway,
    content: str,
    end: tuple[str, str],
    counted_for: str | None,
) -> None:
    with open_chat(measured.gateway, ask(content), missing_bytes=1) as client:
        time.sleep(0.6)
        client.sendall(b" ")
        assert client.recv(1)

    chat = f'chat_seconds_count{{outcome="{counted_for}",version="{ACTIVE}"}}'
    measured.wait_for_ends(request_count(*end) | ({chat: 1} if counted_for else {}))
    seconds = chat.replace("_count", "_sum")
    assert measured.new().get(seconds, 0) < 0.5


def test_a_fault_in_the_gateway_after_the_answer_began_counts_as_an_error(
    measured: MeasuredGateway,
    store: StandInStore,
) -> None:
    store.settling_error = RuntimeError("made up")

    with pytest.raises(httpx2.RemoteProtocolError):
        post(measured.gateway, ask("unreported"))

    fault = request_count("200", "internal_error")
    assert measured.new_counts() == fault | chat_count("complete")


@pytest.mark.parametrize(
    ("method", "path", "key", "counts"),
    [
        ("GET", "models", CLIENT_KEY, request_count("200", "complete", "/v1/models")),
        ("GET", "models", "x", request_count("401", "invalid_api_key", "/v1/models")),
        (
            "GET",
            "models",
            UNCHECKED_KEY,
            request_count("503", "keys_unavailable", "/v1/models"),
        ),
        (
            "DELETE",
            "chat/completions",
            CLIENT_KEY,
            request_count("405", "method_not_allowed"),
        ),
        ("GET", "models/", CLIENT_KEY, request_count("307", "complete", "other")),
        ("GET", "made-up", CLIENT_KEY, request_count("404", "not_found", "other")),
        ("GET", "made-up", "x", request_count("401", "invalid_api_key", "other")),
    ],
)
def test_other_requests_are_counted_by_path_and_status(
    measured: MeasuredGateway,
    method: str,
    path: str,
    key: str,
    counts: dict[str, float],
) -> None:
    headers = {"Authorization": f"Bearer {key}"}

    measured.gateway.request(method, f"/v1/{path}", headers=headers)

    assert measured.new_counts() == counts


@pytest.mark.parametrize(
    ("content", "mode", "counts"),
    [
        ("wait", WHOLE, request_count("none", "hung_up") | chat_count("hung_up")),
        ("stall", STREAM, request_count("200", "hung_up") | chat_count("hung_up")),
    ],
)
def test_a_client_that_hangs_up_is_counted_once(
    measured: MeasuredGateway,
    model: httpx2.Client,
    content: str,
    mode: Json,
    counts: dict[str, float],
) -> None:
    with open_chat(measured.gateway, ask(content, **mode)) as client:
        wait_for_open_calls(model, 1)
        if mode is STREAM:
            assert client.recv(1)

    measured.wait_for_counts(counts)


def test_a_client_that_hangs_up_before_the_body_ends_is_counted_once(
    measured: MeasuredGateway,
) -> None:
    with open_chat(measured.gateway, ask(), missing_bytes=9):
        pass

    measured.wait_for_counts(request_count("none", "hung_up"))


def test_only_a_chat_counts_as_hung_up_when_the_client_leaves_during_the_key_check(
    measured: MeasuredGateway,
    store: StandInStore,
) -> None:
    store.key_check_seconds = 0.5
    url = measured.gateway.base_url
    with socket.create_connection((url.host, url.port or 0)) as client:
        client.sendall(
            b"GET /v1/models HTTP/1.1\r\nHost: gateway\r\n"
            b"Authorization: Bearer key-of-the-client\r\n\r\n",
        )
    with open_chat(measured.gateway, ask()):
        pass

    measured.wait_for_counts(
        request_count("200", "complete", "/v1/models")
        | request_count("none", "hung_up"),
    )


def test_the_time_to_first_text_does_not_stop_at_an_empty_piece(
    measured: MeasuredGateway,
    model: httpx2.Client,
) -> None:
    body = json.dumps(ask("hold", stream=True))
    with measured.gateway.stream("POST", "/v1/chat/completions", content=body) as held:
        pieces = held.iter_lines()
        assert '"content": ""' in next(pieces)
        time.sleep(0.3)
        model.post("/release")
        assert list(pieces)[-2] == "data: [DONE]"

    new = measured.new()
    version = f'version="{ACTIVE}"'
    until_text = new[f'first_text_seconds_sum{{outcome="complete",{version}}}']
    whole_chat = new[f'chat_seconds_sum{{outcome="complete",{version}}}']
    assert 0.3 <= until_text <= whole_chat < 10


def test_a_candidate_has_counts_of_its_own_that_start_at_zero(
    start_gateway: StartGateway,
    store: StandInStore,
) -> None:
    port = free_port()
    store.release = Release(ACTIVE, fake_model.CANDIDATE, 0)
    measured = MeasuredGateway(start_gateway(metrics_port=port), port)

    store.release = Release(ACTIVE, fake_model.CANDIDATE, 100)
    post(measured.gateway, ask("one two", max_tokens=1))

    counted = (
        f'chat_seconds_count{{outcome="complete",version="{fake_model.CANDIDATE}"}}'
    )
    new = {
        k: v for k, v in measured.new().items() if k.startswith("chat_seconds_count")
    }
    assert new == {counted: 1}


def test_chats_on_the_platform_are_missing_and_not_zero_without_the_database(
    measured: MeasuredGateway,
    store: StandInStore,
) -> None:
    def shared() -> dict[str, float]:
        found = measured.samples()
        return {k: v for k, v in found.items() if k.startswith("llm_platform")}

    store.chats = PlatformChats(3, 0, 4)
    counted = shared()
    store.chats = None
    post(measured.gateway, ask())

    assert counted == {
        "llm_platform_running_chats": 3,
        "llm_platform_waiting_chats": 0,
        "llm_platform_waiting_chats_limit": 4,
    }
    assert shared() == {}
    assert measured.new_counts() != {}


def test_the_metrics_have_a_port_of_their_own(measured: MeasuredGateway) -> None:
    response = measured.gateway.get("/metrics")

    assert response.status_code == 404


def test_no_metric_has_a_key_a_team_or_text_from_a_client(
    measured: MeasuredGateway,
) -> None:
    gateway = measured.gateway
    for content in ("", "status 400", "error", "crash"):
        for mode in MODES:
            post(gateway, ask(f"{content} {PROMPT_MARKER}", **mode))
    post(gateway, ask(model=PROMPT_MARKER))
    post(gateway, {PROMPT_MARKER: PROMPT_MARKER})
    gateway.get(f"/v1/{PROMPT_MARKER}?{PROMPT_MARKER}")
    headers = {"Authorization": f"Bearer {PROMPT_MARKER}", "User-Agent": PROMPT_MARKER}
    gateway.get("/v1/models", headers=headers)

    counts = measured.new_counts()
    assert sum(v for k, v in counts.items() if k.startswith("requests")) == 12
    text = measured.text()
    for secret in (PROMPT_MARKER, CLIENT_KEY, fake_model.KEY, *CALLER):
        assert secret not in text


@pytest.mark.parametrize("seconds", ["0", "1801", "inf"])
def test_a_time_limit_that_the_clean_up_could_not_wait_for_is_refused(
    start_gateway: StartGateway,
    seconds: str,
) -> None:
    with pytest.raises(ValidationError):
        start_gateway(max_seconds=seconds)


@pytest.mark.parametrize("key", ["", "made-up-secret\n", "made-up secret"])
def test_a_key_that_fits_no_header_is_refused_without_showing_it(key: str) -> None:
    with pytest.raises(ValidationError) as refused:
        Settings.model_validate(
            {
                "GATEWAY_MODEL_URL": "http://127.0.0.1:8001",
                "GATEWAY_MODEL_KEY": key,
                "GATEWAY_MODEL_NAME": fake_model.MODEL,
                "GATEWAY_DATABASE_URL": "postgresql://127.0.0.1/unused",
            },
        )

    assert [error["loc"] for error in refused.value.errors()] == [
        ("GATEWAY_MODEL_KEY",),
    ]
    assert "made-up" not in str(refused.value)
