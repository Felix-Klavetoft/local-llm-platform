from __future__ import annotations

import os
import secrets
from collections import deque
from http import HTTPStatus
from typing import TYPE_CHECKING, Protocol

from starlette.responses import JSONResponse, Response

if TYPE_CHECKING:
    from collections.abc import Iterable

    from starlette.types import ASGIApp, Receive, Scope, Send

STATUS_PATH = "/generations/"
REMEMBERED = 1000


class OutputProcessor(Protocol):
    external_req_ids: Iterable[str]


class Engine(Protocol):
    output_processor: OutputProcessor

    async def is_sleeping(self) -> bool: ...


class GenerationStatus:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._authorization = f"Bearer {os.environ['VLLM_API_KEY']}".encode()
        self._open: set[str] = set()
        self._ended: deque[str] = deque(maxlen=REMEMBERED)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if not self._has_key(scope):
            await Response(status_code=HTTPStatus.UNAUTHORIZED)(scope, receive, send)
            return
        if scope["path"].startswith(STATUS_PATH):
            generation = scope["path"].removeprefix(STATUS_PATH)
            ended = await self._has_ended(generation, scope["app"].state.engine_client)
            await JSONResponse({"ended": ended})(scope, receive, send)
            return
        name = dict(scope["headers"]).get(b"x-request-id")
        if name is None:
            await self._app(scope, receive, send)
            return
        generation = name.decode("latin-1")
        if generation in self._ended:
            await Response(status_code=HTTPStatus.CONFLICT)(scope, receive, send)
            return
        self._open.add(generation)
        try:
            await self._app(scope, receive, send)
        finally:
            self._open.discard(generation)

    def _has_key(self, scope: Scope) -> bool:
        given = [value for name, value in scope["headers"] if name == b"authorization"]
        return len(given) == 1 and secrets.compare_digest(given[0], self._authorization)

    async def _has_ended(self, generation: str, engine: Engine) -> bool:
        if generation in self._open or any(
            name.startswith(f"chatcmpl-{generation}")
            for name in engine.output_processor.external_req_ids
        ):
            return False
        self._ended.append(generation)
        await engine.is_sleeping()
        return True
