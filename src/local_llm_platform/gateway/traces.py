import asyncio
from contextlib import suppress
from http import HTTPMethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

OTHER = "other"


class LogOnlyKnown:
    def __init__(self, app: ASGIApp, paths: Collection[str]) -> None:
        self.app = app
        self.paths = paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        scope["query_string"] = b""
        scope_of_the_app = dict(scope)
        path = scope["path"] if scope["path"] in self.paths else OTHER
        scope["raw_path"] = path.encode()
        if scope["method"] not in HTTPMethod.__members__:
            scope["method"] = OTHER
        await self.app(scope_of_the_app, receive, send)


class DropUnreadBody:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_on(message: Message) -> None:
            is_end = not message.get("more_body")
            if message["type"] == "http.response.body" and is_end:
                with suppress(TimeoutError):
                    async with asyncio.timeout(0):
                        await receive()
            await send(message)

        await self.app(scope, receive, send_on)
