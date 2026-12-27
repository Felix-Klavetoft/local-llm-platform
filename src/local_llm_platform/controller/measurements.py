import time
from itertools import pairwise
from math import ceil
from typing import TYPE_CHECKING

import httpx2
from pydantic import BaseModel, ValidationError

from local_llm_platform.controller.limits import Tallies, Tally

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from local_llm_platform.controller.requests import ReleaseRequest

ANSWER_SECONDS = 5
SECONDS_BEFORE = 300
WHOLE = "+Inf"
COMPLETE = ("complete",)
FAILED = ("failed", "timed_out")
ENDED = COMPLETE + FAILED
ALL_GATEWAYS_ARE_READ = 'min(up{job="gateway"}) == 1'


class Labels(BaseModel):
    version: str = ""
    outcome: str = ""
    le: str = ""


class Series(BaseModel):
    metric: Labels
    values: list[tuple[float, float]] = []


class Data(BaseModel):
    result: list[Series]


class Answer(BaseModel):
    data: Data


class Moment:
    def __init__(self, at: float, seconds_ago: float) -> None:
        self.at = at
        self._clock_then = time.monotonic() - seconds_ago

    @property
    def seconds_ago(self) -> float:
        return time.monotonic() - self._clock_then


def growth(samples: Iterable[tuple[float, float]], since: float) -> float:
    return sum(
        value - last if value >= last else value
        for (_, last), (at, value) in pairwise(samples)
        if at > since
    )


def bucket(seconds: float) -> str:
    return str(float(seconds))


class Counted:
    def __init__(self, series: list[Series], version: str, since: float) -> None:
        self._series = [each for each in series if each.metric.version == version]
        self._since = since

    def __bool__(self) -> bool:
        return bool(self._series)

    def chats(self, outcomes: Collection[str], within: str = WHOLE) -> int:
        return round(
            sum(
                growth(each.values, self._since)
                for each in self._series
                if each.metric.le == within and each.metric.outcome in outcomes
            ),
        )

    def slow(self, seconds: float, outcomes: Collection[str]) -> Tally:
        chats = self.chats(outcomes)
        return Tally(chats - self.chats(outcomes, bucket(seconds)), chats)


class Prometheus:
    def __init__(self, url: str) -> None:
        self.client = httpx2.AsyncClient(
            base_url=url,
            timeout=ANSWER_SECONDS,
            trust_env=False,
        )

    async def read(
        self,
        versions: Collection[str],
        start: Moment,
        request: ReleaseRequest,
    ) -> dict[str, Tallies] | None:
        async def ask(metric: str, seconds: float) -> list[Series]:
            labels = f'version=~"{"|".join(versions)}",le=~"{bucket(seconds)}|[+]Inf"'
            window = ceil(start.seconds_ago + SECONDS_BEFORE)
            return await self._ask(f"{metric}_bucket{{{labels}}}[{window}s]")

        try:
            if not await self._ask(ALL_GATEWAYS_ARE_READ):
                return None
            chats = await ask("llm_gateway_chat_seconds", request.total.after_seconds)
            texts = await ask(
                "llm_gateway_first_text_seconds",
                request.first_text.after_seconds,
            )
        except httpx2.HTTPError, ValidationError:
            return None
        found: dict[str, Tallies] = {}
        for version in versions:
            ended = Counted(chats, version, start.at)
            streamed = Counted(texts, version, start.at)
            if not (ended and streamed):
                return None
            found[version] = Tallies(
                Tally(ended.chats(FAILED), ended.chats(ENDED)),
                streamed.slow(request.first_text.after_seconds, COMPLETE),
                ended.slow(request.total.after_seconds, COMPLETE),
            )
        return found

    async def _ask(self, query: str) -> list[Series]:
        answer = await self.client.get("/api/v1/query", params={"query": query})
        answer.raise_for_status()
        return Answer.model_validate_json(answer.content).data.result
