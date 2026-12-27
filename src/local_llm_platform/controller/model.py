import asyncio
from typing import TYPE_CHECKING, NamedTuple

import httpx2

from local_llm_platform.controller.limits import Tallies, Tally
from local_llm_platform.controller.requests import QUESTIONS
from local_llm_platform.gateway.errors import GatewayError
from local_llm_platform.gateway.model_server import (
    ModelServer,
    has_text,
    read_chunk,
    whole_events,
)
from local_llm_platform.quality.approval import SECONDS_PER_ANSWER, Verdict, judge

if TYPE_CHECKING:
    from local_llm_platform.controller.requests import ReleaseRequest

SETTINGS = {"stream": True, "temperature": 0, "max_completion_tokens": 200}


class Seconds(NamedTuple):
    to_first_text: float
    total: float


class Model:
    def __init__(self, url: str, key: str, name: str) -> None:
        self._url = url
        self._name = name
        self.server = ModelServer(url, key)

    async def answers(self, version: str) -> bool:
        return await self._time_answer(version, QUESTIONS[0]) is not None

    async def test_quality(self, version: str) -> Verdict:
        async with httpx2.AsyncClient(
            base_url=f"{self._url.rstrip('/')}/versions/{version}",
            headers=self.server.client.headers,
            timeout=None,
            trust_env=False,
        ) as client:
            return await judge(client, self._name)

    async def ask_all(self, version: str, request: ReleaseRequest) -> Tallies | None:
        times: list[Seconds] = []
        for question in QUESTIONS:
            seconds = await self._time_answer(version, question)
            if seconds is None:
                return None
            times.append(seconds)
        chats = len(times)
        limit = request.first_text.after_seconds
        slow_first_text = sum(each.to_first_text > limit for each in times)
        slow_total = sum(each.total > request.total.after_seconds for each in times)
        return Tallies(
            Tally(0, chats),
            Tally(slow_first_text, chats),
            Tally(slow_total, chats),
        )

    async def _time_answer(self, version: str, question: str) -> Seconds | None:
        messages = [{"role": "user", "content": question}]
        body = {"model": self._name, "messages": messages, **SETTINGS}
        clock = asyncio.get_running_loop()
        asked_at = clock.time()
        first_text_at = None
        try:
            async with (
                asyncio.timeout(SECONDS_PER_ANSWER),
                self.server.post(version, "/v1/chat/completions", body) as answer,
            ):
                async for event in whole_events(answer):
                    if read_chunk(event.data).error is not None:
                        return None
                    if first_text_at is None and has_text(event.data):
                        first_text_at = clock.time()
        except GatewayError, TimeoutError:
            return None
        if first_text_at is None:
            return None
        return Seconds(first_text_at - asked_at, clock.time() - asked_at)
