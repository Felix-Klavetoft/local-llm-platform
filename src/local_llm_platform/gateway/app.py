import asyncio
import logging
import os
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from http import HTTPStatus
from typing import Protocol
lazy from collections.abc import AsyncGenerator, Awaitable, Callable

from fastapi import FastAPI
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
lazy from starlette.requests import Request

from local_llm_platform.gateway.access import KeyCheck, RequireKey
from local_llm_platform.gateway.chat_page import page_routes
from local_llm_platform.gateway.completions import ChatCompletions, Quotas
from local_llm_platform.gateway.errors import GatewayError
from local_llm_platform.gateway.metrics import (
    ChatCounter,
    CountRequests,
    Metrics,
    metrics_route,
)
from local_llm_platform.gateway.model_server import ModelServer
from local_llm_platform.gateway.orders import orders_route
from local_llm_platform.gateway.settings import Settings
from local_llm_platform.gateway.side_port import serve_beside
from local_llm_platform.gateway.slots import Slots, SlotStore
from local_llm_platform.gateway.traces import DropUnreadBody, LogOnlyKnown
from local_llm_platform.keys.store import DatabaseDownError, TeamStore

CLEAN_UP_SECONDS = 60
FREE_SLOTS_SECONDS = 5

logger = logging.getLogger("gateway")


class Store(ChatCounter, KeyCheck, Quotas, SlotStore, Protocol):
    def connect(self) -> AbstractAsyncContextManager[None]: ...

    async def clean_up(self) -> None: ...


async def repeat(
    work: Callable[[], Awaitable[None]],
    purpose: str,
    seconds: float,
) -> None:
    while True:
        try:
            await work()
        except DatabaseDownError as error:
            logger.warning("the database could not %s: %s", purpose, error)
        except Exception:
            logger.exception("the gateway could not %s, so it tries again", purpose)
        await asyncio.sleep(seconds)


def build_app(settings: Settings, store: Store) -> FastAPI:
    model = ModelServer(str(settings.model_url), settings.model_key.get_secret_value())
    slots = Slots(model, store)
    metrics = Metrics()

    @asynccontextmanager
    async def hold_connections(_app: FastAPI) -> AsyncGenerator[None]:
        async with (
            model.client,
            store.connect(),
            serve_beside(
                settings.metrics_host,
                settings.metrics_port,
                metrics_route(metrics, store),
            ),
            serve_beside(
                settings.orders_host,
                settings.orders_port,
                orders_route(settings.supervisor_key, store),
            ),
        ):
            repeated = [
                asyncio.create_task(
                    repeat(store.clean_up, "clean up the usage log", CLEAN_UP_SECONDS),
                ),
                asyncio.create_task(
                    repeat(slots.free_old, "free old slots", FREE_SLOTS_SECONDS),
                ),
            ]
            try:
                yield
            finally:
                for task in repeated:
                    task.cancel()
                await asyncio.wait(repeated)

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=hold_connections,
    )

    @app.exception_handler(GatewayError)
    def answer_error(_request: Request, error: GatewayError) -> JSONResponse:
        return JSONResponse(error.body, error.status, error.headers)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        try:
            release = await store.find_release()
        except DatabaseDownError as error:
            logger.warning("the database could not show the release: %s", error)
            return JSONResponse(
                {"status": "the database is not ready"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        if await model.is_healthy(release.active):
            return JSONResponse({"status": "ok"})
        return JSONResponse(
            {"status": "the model server is not ready"},
            HTTPStatus.SERVICE_UNAVAILABLE,
        )

    app.routes.extend(page_routes(settings.max_answer_tokens))

    def models(_request: Request) -> JSONResponse:
        entry = {
            "id": settings.model_name,
            "object": "model",
            "created": 0,
            "owned_by": "local-llm-platform",
        }
        return JSONResponse({"object": "list", "data": [entry]})

    routes = [
        Route("/models", models),
        Route(
            "/chat/completions",
            ChatCompletions(settings, model, store, slots, metrics),
            methods=["POST"],
        ),
    ]
    paths = frozenset(f"/v1{route.path}" for route in routes)
    open_paths = {route.path for route in app.routes if isinstance(route, Route)}
    app.add_middleware(DropUnreadBody)
    app.add_middleware(LogOnlyKnown, paths | open_paths)
    app.routes.append(
        Mount(
            "/v1",
            routes=routes,
            middleware=[
                Middleware(CountRequests, metrics, paths),
                Middleware(RequireKey, store),
            ],
        ),
    )
    return app


def create_app() -> FastAPI:
    settings = Settings.model_validate(dict(os.environ))
    return build_app(settings, TeamStore(str(settings.database_url.get_secret_value())))
