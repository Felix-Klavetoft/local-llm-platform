import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator

    from starlette.types import ASGIApp, Receive, Scope, Send


class FakeEngine:
    def __init__(self) -> None:
        self.external_req_ids: set[str] = set()
        self.output_processor = self
        self.ignores_stop = False
        self.hangs = False

    async def is_sleeping(self) -> bool:
        if self.hangs:
            await asyncio.Event().wait()
        return False

    @contextmanager
    def generating(self, generation: str) -> Generator[None]:
        name = f"chatcmpl-{generation}"
        self.external_req_ids.add(name)
        try:
            yield
        finally:
            if not self.ignores_stop:
                self.external_req_ids.discard(name)


def with_engine(app: ASGIApp, engine: FakeEngine) -> ASGIApp:
    async def call(scope: Scope, receive: Receive, send: Send) -> None:
        scope["app"] = SimpleNamespace(state=SimpleNamespace(engine_client=engine))
        await app(scope, receive, send)

    return call
