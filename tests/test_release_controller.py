import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, create_autospec
lazy from collections.abc import Awaitable, Callable

import asyncpg
import httpx2
import pytest
from prometheus_client.parser import text_string_to_metric_families
from pydantic import ValidationError

from local_llm_platform.controller import book
from local_llm_platform.controller.book import (
    LAST_STAGE,
    STAGES,
    Progress,
    ReleaseBook,
    Stage,
    own_releases,
)
from local_llm_platform.controller.limits import (
    Tallies,
    Tally,
    find_broken,
    find_worse,
)
from local_llm_platform.controller.measurements import Moment, Prometheus
from local_llm_platform.controller.model import Model
from local_llm_platform.controller.requests import REQUESTS, ReleaseRequest
from local_llm_platform.controller.steps import Controller
from local_llm_platform.gateway.metrics import Metrics
from local_llm_platform.keys.quotas import Outcome, Settlement
from local_llm_platform.keys.store import DATABASE_ERRORS
from local_llm_platform.quality.approval import Verdict, judge
from local_llm_platform.releases.versions import read_pinned_versions
from scripts import replay
from tests.fake_model import RIGHT_ANSWERS

REQUEST: dict[str, Any] = {
    "version": "made-up-2",
    "failed": {"most_percent": 2, "most_above_others_percent": 1},
    "first_text": {
        "after_seconds": 2,
        "most_percent": 5,
        "most_above_others_percent": 3,
    },
    "total": {"after_seconds": 30, "most_percent": 5, "most_above_others_percent": 3},
    "chats_per_step": 100,
    "step_seconds": 60,
    "last_step_seconds": 600,
    "longest_step_seconds": 1200,
    "start_seconds": 300,
    "missing_seconds": 60,
}
GOOD = Tally(0, 100)
ALL_GOOD = Tallies(GOOD, GOOD, GOOD)


def read(**changes: object) -> ReleaseRequest:
    return REQUESTS.validate_json(json.dumps({"7": REQUEST | changes}))[7]


@pytest.mark.parametrize(
    "changes",
    [
        {"chats_per_step": 99},
        {"total": REQUEST["total"] | {"after_seconds": 31}},
        {"longest_step_seconds": 899},
        {"made_up": 1},
    ],
)
def test_a_request_that_cannot_be_followed_is_refused(
    changes: dict[str, object],
) -> None:
    assert read().version == "made-up-2"
    with pytest.raises(ValidationError):
        read(**changes)


def test_a_release_from_before_the_timing_rule_goes_on() -> None:
    stored = json.dumps(REQUEST | {"longest_step_seconds": 800})
    step = (STAGES.index(LAST_STAGE), 10, 5, None, None)
    row = ("shifting", 100, "made-up-1", "made-up-2", 7, stored, None, *step)
    connection = AsyncMock()
    connection.fetch.return_value = [row]

    now = asyncio.run(ReleaseBook(connection, owner=1).read())

    assert now is not None
    assert (now.stage, now.is_changed_by_hand) == (LAST_STAGE, False)
    with pytest.raises(ValidationError):
        read(longest_step_seconds=800)


def test_a_replay_offers_only_times_that_a_release_can_have() -> None:
    for seconds in replay.TOTAL_SECONDS:
        request = replay.write_request("made-up-2", seconds)
        assert REQUESTS.validate_json(f'{{"1": {request}}}')


TEXT = '{"choices": [{"delta": {"content": "one"}}]}'
ENDED = '{"choices": [{"delta": {}, "finish_reason": "stop"}]}'
ENDED_ANOTHER = '{"choices": [{"index": 1, "delta": {}, "finish_reason": "stop"}]}'


@pytest.mark.parametrize(
    ("events", "counted"),
    [
        ([TEXT, ENDED, "[DONE]"], "whole"),
        ([ENDED, "[DONE]"], "whole"),
        ([TEXT, "[DONE]"], "failed"),
        ([TEXT, ENDED], "failed"),
        ([TEXT, ENDED_ANOTHER, "[DONE]"], "failed"),
        ([TEXT, '{"error": {"message": "made-up error"}}', "[DONE]"], "failed"),
        ([TEXT, '{"error": {}, "choices": null}', ENDED, "[DONE]"], "failed"),
    ],
)
def test_a_replay_counts_only_whole_answers_as_whole(
    events: list[str],
    counted: str,
) -> None:
    text = "".join(f"data: {event}\n\n" for event in events)
    answer = httpx2.Response(200, text=text)
    transport = httpx2.MockTransport(lambda _: answer)

    with httpx2.Client(base_url="http://made-up", transport=transport) as client:
        assert replay.chat(client, "made-up", 1) == counted


@pytest.mark.parametrize(
    ("tallies", "reason"),
    [
        (Tallies(Tally(2, 100), Tally(5, 100), Tally(5, 100)), None),
        (Tallies(Tally(3, 100), GOOD, GOOD), "failed"),
        (Tallies(Tally(2, 10), Tally(0, 8), Tally(0, 8)), None),
        (Tallies(Tally(3, 10), Tally(0, 7), Tally(0, 7)), "failed"),
        (Tallies(Tally(3, 200), GOOD, GOOD), None),
        (Tallies(GOOD, Tally(6, 100), GOOD), "slow_first_text"),
        (Tallies(GOOD, GOOD, Tally(6, 100)), "slow_total"),
    ],
)
def test_a_limit_breaks_as_soon_as_the_step_can_no_longer_keep_it(
    tallies: Tallies,
    reason: str | None,
) -> None:
    broken = find_broken(read(), tallies)

    assert (broken.reason if broken else None) == reason


@pytest.mark.parametrize(
    ("slow", "slow_for_active", "slow_before", "is_worse"),
    [
        (Tally(3, 100), GOOD, GOOD, False),
        (Tally(4, 100), GOOD, GOOD, True),
        (Tally(4, 100), Tally(9, 900), GOOD, True),
        (Tally(4, 100), Tally(9, 900), Tally(1, 100), False),
        (Tally(4, 100), Tally(1, 100), GOOD, True),
    ],
)
def test_a_candidate_is_compared_with_the_active_version_now_and_before(
    slow: Tally,
    slow_for_active: Tally,
    slow_before: Tally,
    *,
    is_worse: bool,
) -> None:
    others = {
        "now": Tallies(GOOD, slow_for_active, GOOD),
        "before": Tallies(GOOD, slow_before, GOOD),
    }

    worse = find_worse(read(), Tallies(GOOD, slow, GOOD), others)

    assert bool(worse) == is_worse


CANDIDATE = "made-up-2"
STEP_START = 1000
NOW = 1100


class StandInPrometheus:
    def __init__(self) -> None:
        self.series: dict[tuple[tuple[str, str], ...], list[tuple[float, str]]] = {}
        self.last_scrapes: dict[str, float] = {}

    def scrape(self, at: float, instance: str, gateway: Metrics) -> None:
        gateway.show_version_from_zero(CANDIDATE)
        self.last_scrapes[instance] = at
        for family in text_string_to_metric_families(gateway.render(None).decode()):
            for name, labels, value, *_ in family.samples:
                series = {"__name__": name, "instance": instance} | labels
                readings = self.series.setdefault(tuple(series.items()), [])
                readings.append((at, str(value)))

    def forget(self, **labels: str) -> None:
        for each in [each for each in self.series if labels.items() <= set(each)]:
            del self.series[each]

    def change_last(self, value: str, **labels: str) -> None:
        for each, readings in self.series.items():
            if labels.items() <= set(each):
                readings[-1] = (readings[-1][0], value)

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        query = request.url.params["query"]
        if query.endswith("s]"):
            found = [
                {"metric": dict(each), "values": readings}
                for each, readings in self.series.items()
                if dict(each)["__name__"] in query
            ]
        else:
            found = [
                {"metric": {"instance": instance}, "value": [NOW, str(at)]}
                for instance, at in self.last_scrapes.items()
            ]
        return httpx2.Response(200, json={"data": {"result": found}})

    def read(self) -> Tallies | None:
        async def ask() -> dict[str, Tallies] | None:
            prometheus = Prometheus("http://made-up")
            await prometheus.client.aclose()
            prometheus.client = httpx2.AsyncClient(
                base_url="http://made-up",
                transport=httpx2.MockTransport(self.answer),
            )
            async with prometheus.client:
                start = Moment(STEP_START, NOW - STEP_START)
                return await prometheus.read([CANDIDATE], start, read())

        measured = asyncio.run(ask())
        return measured[CANDIDATE] if measured else None


def end_chats(
    gateway: Metrics,
    outcome: Outcome,
    chats: int,
    seconds: float = 0.2,
) -> Metrics:
    for _ in range(chats):
        gateway.count_chat(CANDIDATE, Settlement(outcome, None, None, seconds), seconds)
    return gateway


@pytest.fixture
def measured() -> StandInPrometheus:
    prometheus = StandInPrometheus()
    gateway = end_chats(Metrics(), "complete", 30)
    prometheus.scrape(990, "one", gateway)
    end_chats(gateway, "hung_up", 6, seconds=50)
    prometheus.scrape(1050, "one", end_chats(gateway, "complete", 100))
    prometheus.scrape(1090, "one", end_chats(gateway, "failed", 2))
    return prometheus


ONE_HUNDRED = Tally(0, 100)
WHOLE = Tallies(Tally(2, 102), ONE_HUNDRED, ONE_HUNDRED)


def test_a_step_counts_what_ended_after_its_start(measured: StandInPrometheus) -> None:
    assert measured.read() == WHOLE


@pytest.mark.parametrize(
    ("before", "after", "tallies"),
    [
        ((200, 3, 0), (5, 3, 0), Tallies(Tally(3, 103), ONE_HUNDRED, ONE_HUNDRED)),
        ((6, 0, 4), (9, 0, 0), Tallies(Tally(0, 104), Tally(0, 104), Tally(0, 104))),
        ((1, 2, 0), (1, 2, 0), Tallies(Tally(2, 98), Tally(0, 96), Tally(0, 96))),
    ],
    ids=["failures as before", "more fast chats than before", "all as before"],
)
def test_after_a_restart_every_count_begins_again_in_the_same_reading(
    before: tuple[int, int, int],
    after: tuple[int, int, int],
    tallies: Tallies,
) -> None:
    prometheus = StandInPrometheus()

    def scrape(at: float, gateway: Metrics, chats: tuple[int, int, int]) -> None:
        fast, failed, slow = chats
        end_chats(gateway, "complete", fast)
        end_chats(gateway, "failed", failed)
        prometheus.scrape(at, "one", end_chats(gateway, "complete", slow, seconds=50))

    scrape(990, Metrics(), before)
    started_again = Metrics()
    scrape(1010, started_again, after)
    scrape(1090, started_again, (95, 0, 0))

    assert prometheus.read() == tallies


@pytest.mark.parametrize(
    "lost",
    [
        {"outcome": "failed", "le": "+Inf"},
        {"outcome": "timed_out", "le": "+Inf"},
        {"outcome": "complete", "le": "2.0"},
        {"outcome": "complete", "le": "30.0"},
        {"__name__": "llm_gateway_first_text_seconds_bucket"},
        {},
    ],
    ids=["failed", "timed out", "fast first text", "fast total", "texts", "all"],
)
def test_a_gateway_that_lacks_a_count_is_not_hidden_by_another(
    measured: StandInPrometheus,
    lost: dict[str, str],
) -> None:
    measured.scrape(1090, "two", Metrics())
    assert measured.read() == WHOLE

    measured.forget(instance="one", **lost)

    assert measured.read() is None


def test_old_counts_are_missing_when_their_gateway_still_runs(
    measured: StandInPrometheus,
) -> None:
    measured.scrape(1080, "two", Metrics())
    assert measured.read() == WHOLE

    measured.last_scrapes["two"] = 1090
    assert measured.read() is None

    del measured.last_scrapes["two"]
    assert measured.read() == WHOLE

    measured.last_scrapes["one"] = 1050
    measured.series = {
        each: [reading for reading in readings if reading[0] <= 1050]
        for each, readings in measured.series.items()
    }
    assert measured.read() is None


@pytest.mark.parametrize(
    ("lost_at", "chats"),
    [
        ([], 0),
        ([1050], None),
        ([990], None),
        ([1090], None),
        ([990, 1050, 1090], None),
    ],
)
def test_a_reading_without_a_start_time_is_not_taken_for_a_restart(
    lost_at: list[int],
    chats: int | None,
) -> None:
    prometheus = StandInPrometheus()
    gateway = end_chats(Metrics(), "complete", 100)
    prometheus.scrape(980, "gone before the step", gateway)
    prometheus.last_scrapes.clear()
    for at in (990, 1050, 1090):
        prometheus.scrape(at, "one", gateway)
    for each, readings in prometheus.series.items():
        if ("__name__", "process_start_time_seconds") in each:
            readings[:] = [x for x in readings if x[0] not in {980, *lost_at}]

    tallies = prometheus.read()

    assert (tallies.failed.chats if tallies else None) == chats


@pytest.mark.parametrize("value", ["NaN", "+Inf", "-Inf", "1e999", "1e308", "-1"])
def test_a_count_that_is_no_number_of_chats_is_missing(
    measured: StandInPrometheus,
    value: str,
) -> None:
    measured.change_last(value, outcome="failed", le="+Inf")

    assert measured.read() is None


@pytest.mark.parametrize(
    ("events", "is_ready"),
    [
        ([TEXT, ENDED, "[DONE]"], True),
        ([TEXT, "[DONE]"], False),
        ([TEXT, "{}", ENDED, "[DONE]"], False),
        ([TEXT, '{"choices": [{"del', ENDED, "[DONE]"], False),
        ([TEXT, '{"error": {}}', "[DONE]"], False),
        ([TEXT, ENDED_ANOTHER, "[DONE]"], False),
        ([ENDED, "[DONE]"], False),
        (["{}", "[DONE]"], False),
    ],
)
def test_a_version_is_ready_only_after_a_whole_answer(
    events: list[str],
    *,
    is_ready: bool,
) -> None:
    text = "".join(f"data: {event}\n\n" for event in events)
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, text=text))

    async def warm_up() -> bool:
        model = Model("http://made-up", "made-up-key", "made-up")
        await model.server.client.aclose()
        async with httpx2.AsyncClient(
            base_url="http://made-up",
            transport=transport,
        ) as model.server.client:
            return await model.answers(CANDIDATE)

    assert asyncio.run(warm_up()) == is_ready


def advance(
    stage: Stage,
    seconds: float,
    *,
    breaks_during_questions: bool = False,
    trouble: Moment | None = None,
    test_quality: Callable[[str], Awaitable[Verdict]] | None = None,
) -> AsyncMock:
    book: AsyncMock = create_autospec(ReleaseBook, instance=True)
    book.read.return_value = Progress(
        number=7,
        request=read(),
        stage=stage,
        active="made-up-1",
        running="made-up-2",
        baseline=ALL_GOOD,
        start=Moment(10, seconds),
        trouble=trouble,
    )
    prometheus = create_autospec(Prometheus, instance=True)

    async def measure(versions: list[str], *_: object) -> dict[str, Tallies]:
        return dict.fromkeys(versions, ALL_GOOD)

    prometheus.read.side_effect = measure
    model = create_autospec(Model, instance=True)
    model.server = AsyncMock()
    model.server.is_healthy.return_value = True

    async def answer_questions(*_: object) -> Tallies:
        model.server.is_healthy.return_value = not breaks_during_questions
        return ALL_GOOD

    model.ask_all.side_effect = answer_questions
    model.test_quality.side_effect = test_quality
    controller = Controller(book, model, prometheus, {}, read_pinned_versions())
    asyncio.run(controller.advance())
    return book


def test_a_candidate_that_breaks_during_the_last_questions_is_not_released() -> None:
    good = advance(LAST_STAGE, 700, breaks_during_questions=False)
    broken = advance(LAST_STAGE, 700, breaks_during_questions=True)

    good.finish.assert_awaited_once()
    broken.finish.assert_not_awaited()
    broken.note_trouble.assert_awaited_once_with(is_there=True)


def test_a_good_reading_between_two_outages_ends_the_first_one() -> None:
    old = Moment(10, REQUEST["missing_seconds"] + 5)

    book = advance(LAST_STAGE, 700, breaks_during_questions=True, trouble=old)

    book.stop.assert_not_awaited()
    noted = [each.kwargs["is_there"] for each in book.note_trouble.await_args_list]
    assert noted == [False, True]


@pytest.mark.parametrize(
    ("stage", "longest", "reason"),
    [
        (STAGES[1], REQUEST["start_seconds"], "not_ready"),
        (STAGES[3], REQUEST["longest_step_seconds"], "too_few_chats"),
        (LAST_STAGE, REQUEST["longest_step_seconds"], "measurements_missing"),
    ],
)
def test_a_step_that_is_done_too_late_stops_the_release(
    stage: Stage,
    longest: int,
    reason: str,
) -> None:
    in_time = advance(stage, longest - 5, breaks_during_questions=False)
    late = advance(stage, longest + 5, breaks_during_questions=False)

    in_time.stop.assert_not_awaited()
    late.finish.assert_not_awaited()
    late.start_step.assert_not_awaited()
    [stop] = late.stop.await_args.args
    assert stop.reason == reason


@pytest.mark.parametrize("answers", [0, 30, 49, 50])
def test_only_a_quality_test_with_all_its_answers_gives_a_score(answers: int) -> None:
    asked: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        [message] = json.loads(request.content)["messages"]
        asked.append(message["content"])
        text = {"content": RIGHT_ANSWERS[message["content"]]}
        choices = [{"message": text, "finish_reason": "stop"}]
        status = 200 if len(asked) <= answers else 500
        return httpx2.Response(status, json={"choices": choices})

    async def ask_all(version: str) -> Verdict:
        async with httpx2.AsyncClient(
            base_url="http://made-up",
            transport=httpx2.MockTransport(answer),
        ) as client:
            return await judge(client, version)

    book = advance(STAGES[2], 5, test_quality=ask_all)

    if answers == len(RIGHT_ANSWERS):
        book.start_step.assert_awaited_once_with(STAGES[3], CANDIDATE, None, 50)
        return
    [stop] = book.stop.await_args.args
    assert (stop.reason, stop.right_answers) == ("wrong_answers", None)
    assert stop.detail.endswith("the model server answered with status 500")


SIGNED_IN = (
    b"R\0\0\0\x08\0\0\0\0"
    b"S\0\0\0\x18server_version\x0018.7\0"
    b"Z\0\0\0\x05I"
)


async def go_silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read(8)
    writer.write(b"N")
    await reader.read(1000)
    writer.write(SIGNED_IN)
    await reader.read()
    writer.close()


@pytest.mark.parametrize("work", ["own", "read", "show", "start_step", "finish"])
def test_a_database_that_stops_answering_does_not_hold_the_controller(
    work: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(book, "DATABASE_SECONDS", 0.2)

    async def ask(url: str) -> None:
        if work == "own":
            async with own_releases(url, {}):
                return
        connection = await asyncpg.connect(url)
        releases = ReleaseBook(connection, owner=1)
        match work:
            case "read":
                await releases.read()
            case "show":
                await releases.show()
            case "start_step":
                await releases.start_step(LAST_STAGE, CANDIDATE)
            case _:
                await releases.finish()

    async def meet() -> None:
        async with await asyncio.start_server(go_silent, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with asyncio.timeout(3):
                try:
                    await ask(f"postgresql://made-up@127.0.0.1:{port}/made-up")
                finally:
                    server.close_clients()

    started_at = time.monotonic()
    with pytest.raises(DATABASE_ERRORS):
        asyncio.run(meet())
    assert time.monotonic() - started_at < 2
