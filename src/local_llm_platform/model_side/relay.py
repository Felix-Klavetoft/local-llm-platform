import asyncio
import re
import secrets
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx2
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from local_llm_platform.model_side.copies import name_in_vllm
from local_llm_platform.model_side.generations import GENERATION
from local_llm_platform.model_side.gpu import render

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from starlette.types import Message, Receive, Scope, Send

    from local_llm_platform.model_side.copies import Copy
    from local_llm_platform.model_side.generations import Generations

CHAT = ("POST", b"/v1/chat/completions")
GPU = ("GET", b"/metrics/gpu")
OF_A_VERSION = frozenset({CHAT, ("POST", b"/tokenize"), ("GET", b"/health")})
ALLOWED = OF_A_VERSION | {("GET", b"/metrics")}
REQUEST_HEADERS = frozenset({b"accept", b"content-type"})
CONNECTION_HEADERS = frozenset({b"connection", b"keep-alive", b"transfer-encoding"})
GENERATION_HEADER = b"generation-id"
VERSION_PATH = re.compile(rb"/versions/([a-z0-9.-]+)(/.+)")
GENERATION_PATH = re.compile(rb"/generations/(" + GENERATION.pattern + rb")")


class ClosedError(Exception):
    pass


class Relay:
    def __init__(
        self,
        generations: Generations,
        key: str,
        longest_seconds: float,
        read_gpu: Callable[[], Awaitable[float | None]],
    ) -> None:
        self.copies: dict[str, Copy] = {}
        self.active: str | None = None
        self.generations = generations
        self._authorization = f"Bearer {key}".encode()
        self._longest_seconds = longest_seconds
        self._read_gpu = read_gpu

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope, version = self._without_version(scope)
        route = (scope["method"], scope["raw_path"])
        copy = self.copies.get(version) if version else None
        if not self._has_key(scope):
            answer = _error(HTTPStatus.UNAUTHORIZED, "The key is missing or wrong")
        elif route[0] == "GET" and (asked := GENERATION_PATH.fullmatch(route[1])):
            answer = JSONResponse({"state": self.generations.ask(asked[1].decode())})
        elif route == GPU:
            text = render(await self._read_gpu())
            answer = Response(text, media_type=CONTENT_TYPE_LATEST)
        elif route not in ALLOWED:
            answer = _error(HTTPStatus.NOT_FOUND, "The relay does not have this path")
        elif copy is None or copy.closed.is_set():
            answer = _closed()
        elif route == CHAT:
            await self._generate(copy, scope, receive, send)
            return
        else:
            await self._pass_on(copy, scope, receive, send, [])
            return
        await answer(scope, receive, send)

    def _without_version(self, scope: Scope) -> tuple[Scope, str | None]:
        if found := VERSION_PATH.fullmatch(scope["raw_path"]):
            version, path = found[1].decode(), found[2]
            if version in self.copies and (scope["method"], path) in OF_A_VERSION:
                return {**scope, "raw_path": path}, version
        return scope, self.active

    async def _generate(
        self,
        copy: Copy,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        given = [value for name, value in scope["headers"] if name == GENERATION_HEADER]
        name = b",".join(given) if given else secrets.token_hex(16).encode()
        generation = name.decode("latin-1")
        if not GENERATION.fullmatch(name):
            refusal = _error(HTTPStatus.BAD_REQUEST, "The Generation-Id is not valid")
        elif not copy.start(generation):
            refusal = _error(HTTPStatus.CONFLICT, "The Generation-Id was used before")
        else:
            try:
                named = (b"x-request-id", name_in_vllm(generation).encode())
                await self._pass_on(copy, scope, receive, send, [named])
            finally:
                copy.check_end(generation)
            return
        await refusal(scope, receive, send)

    async def _pass_on(
        self,
        copy: Copy,
        scope: Scope,
        receive: Receive,
        send: Send,
        extra_headers: list[tuple[bytes, bytes]],
    ) -> None:
        started = False

        async def send_on(message: Message) -> None:
            nonlocal started
            started = True
            await send(message)

        try:
            async with asyncio.timeout(self._longest_seconds):
                await first(
                    _forward_until_hangup(copy, scope, receive, send_on, extra_headers),
                    _wait_for_close(copy),
                )
        except TimeoutError:
            refusal = _error(HTTPStatus.GATEWAY_TIMEOUT, "The time limit passed")
        except httpx2.TransportError:
            refusal = _error(HTTPStatus.BAD_GATEWAY, "vLLM did not answer")
        except ClosedError:
            refusal = _closed()
        except asyncio.CancelledError:
            refusal = _error(HTTPStatus.BAD_GATEWAY, "The relay is stopping")
        else:
            return
        if not started:
            await refusal(scope, receive, send)

    def _has_key(self, scope: Scope) -> bool:
        given = [value for name, value in scope["headers"] if name == b"authorization"]
        return len(given) == 1 and secrets.compare_digest(given[0], self._authorization)


async def _forward_until_hangup(
    copy: Copy,
    scope: Scope,
    receive: Receive,
    send: Send,
    extra_headers: list[tuple[bytes, bytes]],
) -> None:
    try:
        body = await Request(scope, receive).body()
    except ClientDisconnect:
        return
    headers = [item for item in scope["headers"] if item[0] in REQUEST_HEADERS]
    await first(
        _forward(copy, scope, [*headers, *extra_headers], body, send),
        _wait_for_hangup(receive),
    )


async def _wait_for_close(copy: Copy) -> None:
    await copy.closed.wait()
    raise ClosedError


async def _forward(
    copy: Copy,
    scope: Scope,
    headers: list[tuple[bytes, bytes]],
    body: bytes,
    send: Send,
) -> None:
    async with copy.vllm.stream(
        scope["method"],
        scope["raw_path"].decode(),
        headers=headers,
        content=body,
    ) as answer:
        await send(
            {
                "type": "http.response.start",
                "status": answer.status_code,
                "headers": [
                    (name, value)
                    for name, value in answer.headers.raw
                    if name.lower() not in CONNECTION_HEADERS
                ],
            },
        )
        async for piece in answer.aiter_raw():
            await send(
                {"type": "http.response.body", "body": piece, "more_body": True},
            )
    await send({"type": "http.response.body"})


async def first(*work: Coroutine[object, object, object]) -> None:
    tasks = [asyncio.create_task(coroutine) for coroutine in work]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)
    for task in done:
        task.result()


async def _wait_for_hangup(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


def _closed() -> JSONResponse:
    return _error(HTTPStatus.SERVICE_UNAVAILABLE, "vLLM is starting")


def _error(status: HTTPStatus, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "code": status}},
        status,
        {"WWW-Authenticate": "Bearer"} if status == HTTPStatus.UNAUTHORIZED else None,
    )
