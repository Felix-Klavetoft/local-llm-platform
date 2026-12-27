import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx2

if TYPE_CHECKING:
    from local_llm_platform.model_side.generations import Generations

POLL_SECONDS = 0.1


def name_in_vllm(generation: str) -> str:
    return f"{generation}."


class Copy:
    def __init__(
        self,
        vllm: httpx2.AsyncClient,
        generations: Generations,
        stop_seconds: float,
    ) -> None:
        self.vllm = vllm
        self.closed = asyncio.Event()
        self.closed.set()
        self.idle = asyncio.Event()
        self.idle.set()
        self._generations = generations
        self._stop_seconds = stop_seconds
        self._running: set[str] = set()
        self._checks: set[asyncio.Task[None]] = set()

    def start(self, generation: str) -> bool:
        if not self._generations.start(generation):
            return False
        self._running.add(generation)
        self.idle.clear()
        return True

    def check_end(self, generation: str) -> None:
        if generation in self._running:
            check = asyncio.create_task(self._wait_for_end(generation))
            self._checks.add(check)
            check.add_done_callback(self._checks.discard)

    def end_all(self) -> None:
        for check in self._checks:
            check.cancel()
        for generation in list(self._running):
            self._end(generation)

    def _end(self, generation: str) -> None:
        self._running.discard(generation)
        self._generations.end(generation)
        if not self._running:
            self.idle.set()

    async def _wait_for_end(self, generation: str) -> None:
        try:
            async with asyncio.timeout(self._stop_seconds):
                while True:
                    if await self._has_ended(generation):
                        self._end(generation)
                        return
                    await asyncio.sleep(POLL_SECONDS)
        except TimeoutError:
            self.closed.set()

    async def _has_ended(self, generation: str) -> bool:
        try:
            answer = await self.vllm.get(f"/generations/{name_in_vllm(generation)}")
        except httpx2.HTTPError:
            return False
        return (
            answer.status_code == HTTPStatus.OK and answer.content == b'{"ended":true}'
        )
