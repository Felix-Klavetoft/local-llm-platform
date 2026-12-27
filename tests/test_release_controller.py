import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import httpx2
import pytest
from pydantic import ValidationError

from local_llm_platform.controller.book import (
    LAST_STAGE,
    STAGES,
    Progress,
    ReleaseBook,
    Stage,
)
from local_llm_platform.controller.limits import (
    Tallies,
    Tally,
    find_broken,
    find_worse,
)
from local_llm_platform.controller.measurements import Moment, Prometheus, growth
from local_llm_platform.controller.model import Model
from local_llm_platform.controller.requests import REQUESTS, ReleaseRequest
from local_llm_platform.controller.steps import Controller
from local_llm_platform.releases.versions import read_pinned_versions
from scripts import replay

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


@pytest.mark.parametrize(
    ("middle", "counted"),
    [
        ("", "whole"),
        ('data: {"error": {"message": "made-up error"}}\n\n', "failed"),
    ],
)
def test_a_replay_counts_an_answer_with_an_error_in_it_as_failed(
    middle: str,
    counted: str,
) -> None:
    text = 'data: {"choices": [{"delta": {"content": "one"}}]}\n\n'
    answer = httpx2.Response(200, text=f"{text}{middle}data: [DONE]\n\n")
    transport = httpx2.MockTransport(lambda _: answer)

    with httpx2.Client(base_url="http://made-up", transport=transport) as client:
        assert replay.chat(client, "made-up", 1) == counted


@pytest.mark.parametrize(
    ("samples", "grown"),
    [
        ([(5, 10), (10, 12), (15, 13), (20, 20)], 8),
        ([(5, 10), (10, 12), (15, 3), (20, 4)], 4),
        ([(15, 6), (20, 9)], 3),
        ([(5, 10), (10, 12), (15, 13)], 1),
        ([(5, 10), (10, 12)], 0),
    ],
    ids=["goes on", "started again", "no reading before", "ended", "ended before"],
)
def test_a_step_counts_what_came_after_its_start(
    samples: list[tuple[float, float]],
    grown: float,
) -> None:
    assert growth(samples, since=12) == grown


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


def test_only_complete_answers_count_for_the_time_to_first_text() -> None:
    def answer(request: httpx2.Request) -> httpx2.Response:
        found = [
            {
                "metric": {"version": "made-up-2", "outcome": outcome, "le": le},
                "values": [[5, 0], [15, chats]],
            }
            for outcome, within, all_chats in (("complete", 99, 99), ("hung_up", 0, 6))
            for le, chats in (("2.0", within), ("30.0", within), ("+Inf", all_chats))
            if le in request.url.params["query"] or le == "+Inf"
        ]
        return httpx2.Response(200, json={"data": {"result": found}})

    async def measure() -> dict[str, Tallies] | None:
        prometheus = Prometheus("http://made-up")
        await prometheus.client.aclose()
        prometheus.client = httpx2.AsyncClient(
            base_url="http://made-up",
            transport=httpx2.MockTransport(answer),
        )
        async with prometheus.client:
            return await prometheus.read(["made-up-2"], Moment(10, 10), read())

    ended = Tally(0, 99)
    assert asyncio.run(measure()) == {"made-up-2": Tallies(ended, ended, ended)}


def advance(
    stage: Stage,
    seconds: float,
    *,
    breaks_during_questions: bool,
    trouble: Moment | None = None,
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
