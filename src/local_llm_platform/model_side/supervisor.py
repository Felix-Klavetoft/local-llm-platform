import asyncio
import logging
import secrets
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING

import httpx2
from pydantic import ValidationError

from local_llm_platform.model_side import vllm
from local_llm_platform.model_side.copies import Copy
from local_llm_platform.model_side.relay import first
from local_llm_platform.releases.state import Orders

if TYPE_CHECKING:
    from asyncio.subprocess import Process
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from local_llm_platform.model_side.relay import Relay
    from local_llm_platform.releases.versions import ModelVersion, PinnedVersions

type ReadOrders = Callable[[], Awaitable[Orders | None]]

MOST_COPIES = 2
START_SECONDS = 120
RETRY_SECONDS = 5
FETCH_SECONDS = 2
LATE_CHAT_SECONDS = 5
WATCH_SECONDS = 1

logger = logging.getLogger("model side")


class FailedError(Exception):
    pass


class NotOrderedError(Exception):
    pass


async def _fail_when_ended(process: Process) -> None:
    code = await process.wait()
    message = f"vLLM ended by itself, with exit code {code}"
    raise FailedError(message)


async def _fail_when_closed(copy: Copy) -> None:
    await copy.closed.wait()
    message = "vLLM did not end a generation in time and was stopped"
    raise FailedError(message)


async def _fail_when_silent(copy: Copy, seconds: float) -> None:
    while True:
        try:
            await asyncio.wait_for(vllm.wait_until_ready(copy.vllm), seconds)
        except TimeoutError:
            message = f"vLLM did not count tokens within {seconds} seconds"
            raise FailedError(message) from None
        await asyncio.sleep(WATCH_SECONDS)


class OrderDesk:
    def __init__(self, client: httpx2.AsyncClient) -> None:
        self._client = client
        self._problem = ""

    async def read(self) -> Orders | None:
        try:
            answer = await self._client.get("/orders")
            answer.raise_for_status()
            orders = Orders.model_validate_json(answer.content)
        except httpx2.HTTPStatusError as error:
            self._report(f"the answer was {error.response.status_code}")
        except (httpx2.HTTPError, ValidationError) as error:
            self._report(type(error).__name__)
        else:
            self._problem = ""
            return orders
        return None

    def _report(self, problem: str) -> None:
        if problem != self._problem:
            logger.warning("no orders, so nothing changes: %s", problem)
        self._problem = problem


@dataclass
class Supervisor:
    relay: Relay
    pinned: PinnedVersions
    home: Path
    groups: Path
    stop_seconds: float
    address: str
    _ordered: frozenset[str] = frozenset()
    _is_stopping: bool = False
    _changed: asyncio.Event = field(default_factory=asyncio.Event)
    _running: set[str] = field(default_factory=set[str])

    async def order_first(self) -> Orders:
        return Orders(active=self.pinned.first, candidate=None)

    async def follow(self, read: ReadOrders) -> str:
        latest = None
        problem = ""
        try:
            async with asyncio.TaskGroup() as copies:
                while True:
                    if orders := await read():
                        if orders != latest:
                            self._report(orders)
                        latest = orders
                        self._apply(orders, copies)
                    await asyncio.sleep(FETCH_SECONDS)
        except* vllm.StillRunningError as errors:
            problem = ", ".join(map(str, errors.exceptions))
        return problem

    def stop(self) -> None:
        self._is_stopping = True
        self._tell()

    def _report(self, orders: Orders) -> None:
        logger.info(
            "orders: active version %s, candidate %s",
            orders.active,
            orders.candidate or "none",
        )
        for name in orders.versions:
            if name not in self.pinned.versions:
                logger.error("git does not pin version %s, so it is not started", name)

    def _apply(self, orders: Orders, copies: asyncio.TaskGroup) -> None:
        if self._is_stopping:
            return
        self.relay.active = orders.active
        self._ordered = frozenset(orders.versions)
        self._tell()
        for name in orders.versions:
            if name in self._running or len(self._running) == MOST_COPIES:
                continue
            if version := self.pinned.versions.get(name):
                self._running.add(name)
                copies.create_task(self._keep_running(name, version))

    def _tell(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def _until(self, is_true: Callable[[], bool]) -> None:
        while not is_true():
            await self._changed.wait()

    async def _happens(self, is_true: Callable[[], bool], seconds: float) -> bool:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._until(is_true), seconds)
        return is_true()

    def _may_start(self, name: str) -> bool:
        return name in self._ordered and not self._is_stopping

    async def _keep_running(self, name: str, version: ModelVersion) -> None:
        port, key = vllm.free_port(), secrets.token_urlsafe(32)
        async with vllm.connect(port, key) as client:
            copy = Copy(client, self.relay.generations, self.stop_seconds)
            start = partial(
                vllm.running,
                self.home,
                version,
                port,
                key,
                self.groups / name,
            )
            try:
                while self._may_start(name):
                    self.relay.copies[name] = copy
                    problem = await asyncio.to_thread(
                        vllm.find_problem,
                        self.home,
                        version,
                    ) or await self._run(name, copy, start)
                    if problem:
                        logger.warning("version %s: %s", name, problem)
                        await self._happens(
                            lambda: not self._may_start(name),
                            RETRY_SECONDS,
                        )
            finally:
                self.relay.copies.pop(name, None)
                self._running.remove(name)
        logger.info("version %s is stopped", name)

    async def _run(
        self,
        name: str,
        copy: Copy,
        start: Callable[[], AbstractAsyncContextManager[Process]],
    ) -> str | None:
        if not self._may_start(name):
            return None
        problem = None
        try:
            async with start() as process:
                logger.info("starting vLLM with version %s", name)
                try:
                    await self._wait_until_ready(name, copy, process)
                    copy.closed.clear()
                    logger.info("version %s is ready on %s", name, self.address)
                    await first(
                        self._wait_until_unused(name, copy),
                        _fail_when_ended(process),
                        _fail_when_closed(copy),
                        _fail_when_silent(copy, self.stop_seconds),
                    )
                finally:
                    copy.closed.set()
        except NotOrderedError:
            pass
        except FailedError as error:
            problem = str(error)
        except OSError as error:
            problem = f"vLLM could not start: {error}"
        copy.end_all()
        return problem

    async def _wait_until_ready(self, name: str, copy: Copy, process: Process) -> None:
        async def leave_when_unwanted() -> None:
            await self._until(lambda: not self._may_start(name))
            raise NotOrderedError

        try:
            async with asyncio.timeout(START_SECONDS):
                await first(
                    vllm.wait_until_ready(copy.vllm),
                    leave_when_unwanted(),
                    _fail_when_ended(process),
                )
        except TimeoutError:
            message = f"vLLM was not ready after {START_SECONDS} seconds"
            raise FailedError(message) from None

    async def _wait_until_unused(self, name: str, copy: Copy) -> None:
        def is_ordered() -> bool:
            return name in self._ordered

        while True:
            await self._until(lambda: not is_ordered())
            logger.info("version %s is no longer ordered and ends its answers", name)
            if not await self._happens(is_ordered, LATE_CHAT_SECONDS):
                del self.relay.copies[name]
                await first(copy.idle.wait(), self._until(is_ordered))
                if copy.idle.is_set() and not is_ordered():
                    return
                self.relay.copies[name] = copy
            logger.info("version %s goes on, because it is ordered again", name)
