import asyncio
import socket
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, override

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware

from local_llm_platform.gateway.traces import DropUnreadBody, LogOnlyKnown

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator
    from ipaddress import IPv4Address

    from starlette.routing import Route


class Server(uvicorn.Server):
    @override
    @contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


@asynccontextmanager
async def serve_beside(
    host: IPv4Address,
    port: int | None,
    route: Route,
) -> AsyncGenerator[None]:
    if port is None:
        yield
        return
    listener = socket.create_server((str(host), port))
    server = Server(
        uvicorn.Config(
            Starlette(
                routes=[route],
                middleware=[
                    Middleware(LogOnlyKnown, {route.path}),
                    Middleware(DropUnreadBody),
                ],
            ),
            lifespan="off",
            log_config=None,
            proxy_headers=False,
            timeout_graceful_shutdown=1,
        ),
    )
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        yield
    finally:
        server.should_exit = True
        await serving
