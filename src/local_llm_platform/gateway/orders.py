import logging
from http import HTTPStatus
from secrets import compare_digest
from typing import TYPE_CHECKING, Protocol

from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from local_llm_platform.gateway.access import sent_key
from local_llm_platform.keys.store import DatabaseDownError

if TYPE_CHECKING:
    from pydantic import Secret
    from starlette.requests import Request

    from local_llm_platform.releases.state import Release

logger = logging.getLogger("gateway")


class ReleaseStore(Protocol):
    async def find_release(self) -> Release: ...


def orders_route(key: Secret[str] | None, store: ReleaseStore) -> Route:
    async def show(request: Request) -> Response:
        sent = sent_key(request.scope)
        if not (sent and key and compare_digest(sent, key.get_secret_value())):
            return JSONResponse(
                {"status": "the key is missing or wrong"},
                HTTPStatus.UNAUTHORIZED,
                {"WWW-Authenticate": "Bearer"},
            )
        try:
            release = await store.find_release()
        except DatabaseDownError as error:
            logger.warning("the database could not show the release: %s", error)
            return JSONResponse(
                {"status": "the database is not ready"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        return JSONResponse(release.orders.model_dump())

    return Route("/orders", show)
