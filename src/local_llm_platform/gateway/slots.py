import asyncio
import logging
from typing import Protocol
lazy from uuid import UUID

from local_llm_platform.keys.store import DatabaseDownError
lazy from local_llm_platform.gateway.model_server import ModelServer

RELEASE_SECONDS = 1
POLL_SECONDS = 0.05

logger = logging.getLogger("gateway")


class SlotStore(Protocol):
    async def find_old_slots(self) -> list[UUID]: ...

    async def free_slot(self, reservation: UUID) -> None: ...


class Slots:
    def __init__(self, model: ModelServer, store: SlotStore) -> None:
        self.model = model
        self.store = store

    async def release(self, reservation: UUID) -> None:
        try:
            async with asyncio.timeout(RELEASE_SECONDS):
                while True:
                    if await self.free_if_ended(reservation):
                        return
                    await asyncio.sleep(POLL_SECONDS)
        except TimeoutError:
            logger.warning(
                "the model server has not said that chat %s ended, "
                "so its slot stays taken until it does",
                reservation,
            )
        except DatabaseDownError as error:
            logger.warning("the database could not free a slot: %s", error)

    async def free_old(self) -> None:
        for each in await self.store.find_old_slots():
            await self.free_if_ended(each)

    async def free_if_ended(self, reservation: UUID) -> bool:
        if not await self.model.has_ended(reservation):
            return False
        await self.store.free_slot(reservation)
        return True
