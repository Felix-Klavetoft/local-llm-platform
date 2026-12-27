import logging
import re
from typing import TYPE_CHECKING, Protocol

from starlette.datastructures import Headers

from local_llm_platform.gateway.errors import ErrorCode, GatewayError, invalid_key
from local_llm_platform.keys.store import DatabaseDownError
lazy from local_llm_platform.keys.quotas import Caller

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

BEARER = re.compile("bearer +([!-~]+)", re.IGNORECASE)

logger = logging.getLogger("gateway")


class KeyCheck(Protocol):
    async def find_caller(self, key: str) -> Caller | None: ...


def sent_key(scope: Scope) -> str | None:
    values = Headers(scope=scope).getlist("authorization")
    if len(values) != 1:
        return None
    bearer = BEARER.fullmatch(values[0])
    return bearer[1] if bearer else None


class DropQuery:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope["query_string"] = b""
        await self.app(scope, receive, send)


class RequireKey:
    def __init__(self, app: ASGIApp, keys: KeyCheck) -> None:
        self.app = app
        self.keys = keys

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        key = sent_key(scope)
        caller = await self.find_caller(key) if key else None
        if caller is None:
            raise invalid_key()
        scope["caller"] = caller
        await self.app(scope, receive, send)

    async def find_caller(self, key: str) -> Caller | None:
        try:
            return await self.keys.find_caller(key)
        except DatabaseDownError as error:
            logger.warning("the database could not check a key: %s", error)
            raise GatewayError(
                ErrorCode.KEYS_UNAVAILABLE,
                "the gateway cannot check keys right now",
            ) from None
