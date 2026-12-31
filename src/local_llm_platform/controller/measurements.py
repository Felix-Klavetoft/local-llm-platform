import time
from collections import defaultdict
from itertools import pairwise
from math import ceil
from typing import TYPE_CHECKING, Annotated, NamedTuple

import httpx2
from pydantic import BaseModel, Field, ValidationError

from local_llm_platform.controller.limits import Tallies, Tally

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from local_llm_platform.controller.requests import ReleaseRequest

ANSWER_SECONDS = 5
SECONDS_BEFORE = 300
LONGEST_BETWEEN_READINGS = 30
WHOLE = "+Inf"
ENDED = ("complete", "failed", "timed_out")
STARTED_AT = "process_start_time_seconds"
CHATS = "llm_gateway_chat_seconds_bucket"
TEXTS = "llm_gateway_first_text_seconds_bucket"
GATEWAYS = 'up{job="gateway"}'
WHEN_ALL_WERE_READ = f"timestamp({GATEWAYS}) and on() min({GATEWAYS}) == 1"

type Number = Annotated[float, Field(ge=0, lt=2**53, allow_inf_nan=False)]
type Sample = tuple[Number, Number]


class Count(NamedTuple):
    metric: str
    outcome: str
    within: str


class Labels(BaseModel):
    name: str = Field("", alias="__name__")
    instance: str = ""
    version: str = ""
    outcome: str = ""
    le: str = ""


class Series(BaseModel):
    metric: Labels
    values: list[Sample] = []
    value: Sample = (0, 0)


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


class Reading:
    def __init__(self) -> None:
        self.started_at: float | None = None
        self.counts: dict[tuple[str, Count], float] = {}


type Readings = Mapping[float, Reading]


def bucket(seconds: float) -> str:
    return str(float(seconds))


def by_gateway(series: Iterable[Series]) -> dict[str, Readings]:
    gateways: defaultdict[str, defaultdict[float, Reading]] = defaultdict(
        lambda: defaultdict(Reading),
    )
    for each in series:
        labels = each.metric
        count = Count(labels.name, labels.outcome, labels.le)
        for at, value in each.values:
            reading = gateways[labels.instance][at]
            if labels.name == STARTED_AT:
                reading.started_at = value
            else:
                reading.counts[labels.version, count] = value
    return dict(gateways)


class Counted:
    def __init__(self, version: str, request: ReleaseRequest) -> None:
        self._version = version
        self._first_text = bucket(request.first_text.after_seconds)
        self._total = bucket(request.total.after_seconds)
        self._grown = {
            Count(CHATS, outcome, within): 0.0
            for outcome in ENDED
            for within in (self._total, WHOLE)
        } | {
            Count(TEXTS, "complete", within): 0.0
            for within in (self._first_text, WHOLE)
        }

    def add(self, readings: Readings, last_read: float, since: float) -> bool:
        needed = [(self._version, count) for count in self._grown]
        seen = [
            at
            for at, reading in readings.items()
            if any(each in reading.counts for each in needed)
        ]
        newest = max([last_read, *seen])
        if newest <= since:
            return True
        last_before = max((at for at in seen if at <= since), default=since)
        with_start = {at for at in seen if readings[at].started_at is not None}
        whole = sorted(
            at
            for at in with_start
            if all(each in readings[at].counts for each in needed)
        )
        if max(whole, default=0) < newest or any(
            at >= last_before for at in seen if at not in with_start
        ):
            return False
        for before, at in pairwise(whole):
            if at > since:
                self._add_growth(readings[before], readings[at])
        return True

    def _add_growth(self, before: Reading, after: Reading) -> None:
        grown = {
            count: after.counts[self._version, count]
            - before.counts[self._version, count]
            for count in self._grown
        }
        has_restarted = (
            after.started_at != before.started_at or min(grown.values()) < 0
        )
        for count, growth in grown.items():
            self._grown[count] += (
                after.counts[self._version, count] if has_restarted else growth
            )

    def tallies(self) -> Tallies:
        failed = sum(
            self._chats(CHATS, outcome, WHOLE) for outcome in ("failed", "timed_out")
        )
        complete = self._chats(CHATS, "complete", WHOLE)
        return Tallies(
            Tally(failed, failed + complete),
            self._slow(TEXTS, self._first_text),
            self._slow(CHATS, self._total),
        )

    def _chats(self, metric: str, outcome: str, within: str) -> int:
        return round(self._grown[Count(metric, outcome, within)])

    def _slow(self, metric: str, within: str) -> Tally:
        chats = self._chats(metric, "complete", WHOLE)
        return Tally(chats - self._chats(metric, "complete", within), chats)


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
        times = {bucket(request.first_text.after_seconds)}
        times.add(bucket(request.total.after_seconds))
        labels = (
            f'__name__=~"{STARTED_AT}|{CHATS}|{TEXTS}",job="gateway",'
            f'version=~"{"|".join(versions)}|",le=~"{"|".join(sorted(times))}|[+]Inf|"'
        )
        window = ceil(start.seconds_ago + SECONDS_BEFORE)
        try:
            running = await self._ask(WHEN_ALL_WERE_READ)
            gateways = by_gateway(await self._ask(f"{{{labels}}}[{window}s]"))
        except httpx2.HTTPError, ValidationError:
            return None
        last_read = {each.metric.instance: each.value for each in running}
        if not last_read or any(
            now - at > LONGEST_BETWEEN_READINGS for now, at in last_read.values()
        ):
            return None
        found: dict[str, Tallies] = {}
        for version in versions:
            counted = Counted(version, request)
            for instance in gateways.keys() | last_read.keys():
                _, last = last_read.get(instance, (0, 0))
                if not counted.add(gateways.get(instance, {}), last, start.at):
                    return None
            found[version] = counted.tallies()
        return found

    async def _ask(self, query: str) -> list[Series]:
        answer = await self.client.get("/api/v1/query", params={"query": query})
        answer.raise_for_status()
        return Answer.model_validate_json(answer.content).data.result
