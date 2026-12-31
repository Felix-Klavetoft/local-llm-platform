import asyncio
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import NamedTuple
from uuid import uuid4
lazy from collections.abc import Awaitable, Callable
lazy from pathlib import Path

import httpx2
import pytest

from integration.parts import (
    UNLIMITED,
    Database,
    DatabaseWithClock,
    Key,
    Launch,
    Row,
)
from local_llm_platform.keys.quotas import Caller, Limits, Settlement, Tokens
from local_llm_platform.keys.store import TeamStore
from local_llm_platform.releases.state import Choice, Release
from local_llm_platform.releases.versions import read_pinned_versions
from tests.test_gateway import MODES, ask, error_code, events, wait_for_open_calls

type Action = Callable[[TeamStore], Awaitable[object]]

NOON = datetime(2026, 12, 3, 12, tzinfo=UTC)
LAST_SECONDS = datetime(2026, 12, 31, 23, 59, 50, tzinfo=UTC)
MIDNIGHT = datetime(2027, 1, 1, tzinfo=UTC)
LONGEST_CHECK_SECONDS = 10
MARKER = "marker-in-the-text"
VERSION = read_pinned_versions().first
CHOICE = Choice(VERSION, Release(VERSION, None, 0))
REAL = Settlement("complete", Tokens(3, 4), 0.5, 1.5)
LOCK_PLATFORM = "SELECT FROM platform WHERE concurrent_requests > $1 FOR UPDATE"
LOCK_USAGE_OF_TEAM = "SELECT FROM usage WHERE team = $1 FOR UPDATE"
UNKNOWN = Settlement("hung_up", None, None, 2.5)


class Stage(NamedTuple):
    name: str
    content: str
    left: list[Row]


RESERVED = Row("running", Tokens(1, 9), is_estimated=True)
STAGES = [
    Stage("counting", "uncounted", []),
    Stage("reserving", "one", []),
    Stage("waiting", "wait", [RESERVED]),
    Stage("streaming", "stall", [RESERVED]),
    Stage("settling", "hold", [Row("complete", Tokens(1, 1), is_estimated=False)]),
]


def post(
    client: httpx2.Client,
    key: Key,
    content: str = "one two",
    **settings: object,
) -> httpx2.Response:
    return client.post(
        "/v1/chat/completions",
        json=ask(content, **settings),
        headers={"Authorization": f"Bearer {key.text}"},
    )


def refusal(response: httpx2.Response) -> tuple[int, str, str]:
    return (
        response.status_code,
        error_code(response),
        response.headers.get("retry-after", ""),
    )


def wait_for_rows(database: Database, team: str, rows: list[Row]) -> None:
    deadline = time.monotonic() + 10
    while (found := database.rows(team)) != rows:
        assert time.monotonic() < deadline, f"team {team} has {found}"
        time.sleep(0.05)


def wait_for_blocked(database: Database, count: int) -> None:
    deadline = time.monotonic() + 10
    sql = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = $1"
    while database.query(sql, "Lock")[0][0] != count:
        assert time.monotonic() < deadline, f"never {count} blocked at once"
        time.sleep(0.02)


def use_store(url: str, action: Action) -> None:
    async def run() -> None:
        store = TeamStore(url)
        async with store.connect():
            await action(store)

    asyncio.run(run())


def clean_up(database_with_clock: DatabaseWithClock) -> None:
    use_store(database_with_clock.url, lambda store: store.clean_up())


@pytest.mark.parametrize(
    ("limits", "code"),
    [
        (Limits(7, UNLIMITED, UNLIMITED), "requests_per_minute_reached"),
        (Limits(UNLIMITED, 79, UNLIMITED), "tokens_per_day_reached"),
        (Limits(UNLIMITED, UNLIMITED, 7), "concurrent_requests_reached"),
    ],
)
def test_many_requests_at_once_in_two_gateways_never_pass_a_limit(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    limits: Limits,
    code: str,
) -> None:
    team = code.replace("_", "-")
    key = database.new_team(team, *limits)

    with ThreadPoolExecutor(40) as threads:
        asked = [
            threads.submit(post, client, key, "hold", max_tokens=10)
            for client in gateways * 20
        ]
        try:
            first = islice(as_completed(asked, timeout=20), 33)
            refused = [each.result() for each in first]
            wait_for_open_calls(model, 7)
        finally:
            model.post("/release")

    assert {(each.status_code, error_code(each)) for each in refused} == {(429, code)}
    statuses = [each.result().status_code for each in asked]
    assert sorted(statuses) == [200] * 7 + [429] * 33
    settled = Row("complete", Tokens(1, 1), is_estimated=False)
    assert database.rows(team) == [settled] * 7


def test_a_team_with_nothing_left_never_makes_the_model_count(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
) -> None:
    key = database.new_team("nothing-left", 1, UNLIMITED, 1)
    database.query(
        "INSERT INTO queue (id, team, seen_at) "
        "SELECT gen_random_uuid(), $1, now() - interval '1 minute' "
        "FROM generate_series(1, 2)",
        "nothing-left",
    )

    assert post(gateways[0], key).status_code == 200
    refused = [refusal(post(each, key)) for each in gateways * 3]

    assert {(status, code) for status, code, _ in refused} == {
        (429, "requests_per_minute_reached"),
    }
    assert model.get("/calls").json()["counted"] == 1


def test_the_keys_of_a_team_share_its_limits(
    database: Database,
    gateways: list[httpx2.Client],
) -> None:
    one, two = gateways
    first = database.new_team("shared", requests_per_minute=3)
    other_team = database.new_team("not-shared", requests_per_minute=3)
    second = database.new_key("create", "shared")
    assert post(one, first).status_code == 200
    assert post(two, second).status_code == 200

    replacement = database.new_key("replace", first.id)
    assert database.command("revoke", second.id).code == 0
    third = database.new_key("create", "shared")

    assert post(one, first).status_code == 401
    assert post(two, second).status_code == 401
    assert post(two, replacement).status_code == 200
    assert post(one, replacement).status_code == 429
    assert post(two, third).status_code == 429
    assert post(one, other_team).status_code == 200


def test_a_new_limit_holds_on_the_next_request(
    database: Database,
    gateways: list[httpx2.Client],
) -> None:
    key = database.new_team("changed", requests_per_minute=1)
    assert [post(each, key).status_code for each in gateways] == [200, 429]

    with ThreadPoolExecutor() as threads:
        with database.locked(LOCK_PLATFORM, 0):
            raising = threads.submit(
                database.command,
                "limit",
                "changed",
                "--requests-per-minute=2",
            )
            wait_for_blocked(database, 1)
        raised = raising.result()

    assert "2 requests per minute, use 999999999 tokens" in raised.err
    assert [post(each, key).status_code for each in gateways] == [200, 429]
    assert database.command("limit", "no-such-team").code == 1


def test_a_place_in_the_minute_is_free_after_sixty_seconds(
    database_with_clock: DatabaseWithClock,
    gateway_with_clock: httpx2.Client,
) -> None:
    key = database_with_clock.new_team("minute", requests_per_minute=2)

    def ask_after(seconds: float) -> tuple[int, str, str] | int:
        database_with_clock.show_time(NOON + timedelta(seconds=seconds))
        answer = post(gateway_with_clock, key)
        return 200 if answer.status_code == 200 else refusal(answer)

    code = "requests_per_minute_reached"
    assert ask_after(0) == 200
    assert ask_after(10) == 200
    assert ask_after(20) == (429, code, "40")
    assert ask_after(59.5) == (429, code, "1")
    assert ask_after(60) == 200
    assert ask_after(60.5) == (429, code, "10")
    assert ask_after(70) == 200


def test_a_request_counts_on_the_utc_day_it_came_in(
    database_with_clock: DatabaseWithClock,
    gateway_with_clock: httpx2.Client,
    model: httpx2.Client,
) -> None:
    key = database_with_clock.new_team("midnight", tokens_per_day=20)

    def ask_for(longest: int) -> int:
        answer = post(gateway_with_clock, key, "one", max_tokens=longest)
        return answer.status_code

    database_with_clock.show_time(LAST_SECONDS)
    with ThreadPoolExecutor() as threads:
        running = threads.submit(post, gateway_with_clock, key, "hold", max_tokens=9)
        try:
            wait_for_open_calls(model, 1)
            assert ask_for(10) == 429
            assert ask_for(9) == 200
            refused = post(gateway_with_clock, key, "one", max_tokens=9)
            assert refusal(refused) == (429, "tokens_per_day_reached", "10")
            assert ask_for(7) == 200

            database_with_clock.show_time(MIDNIGHT)

            assert ask_for(19) == 200
        finally:
            model.post("/release")
        assert running.result().status_code == 200
    assert ask_for(17) == 200
    assert ask_for(16) == 429
    days = database_with_clock.query(
        "SELECT (admitted_at AT TIME ZONE 'UTC')::date::text, count(*), "
        "sum(prompt_tokens + answer_tokens) FROM usage WHERE team = $1 "
        "GROUP BY 1 ORDER BY 1",
        "midnight",
    )
    assert [tuple(day) for day in days] == [("2026-12-31", 3, 6), ("2027-01-01", 2, 4)]


def test_a_chat_counts_from_when_its_wait_for_the_lock_is_over(
    database_with_clock: DatabaseWithClock,
    gateway_with_clock: httpx2.Client,
) -> None:
    key = database_with_clock.new_team(
        "patient",
        requests_per_minute=2,
        tokens_per_day=20,
    )
    database_with_clock.show_time(MIDNIGHT - timedelta(seconds=59))
    assert post(gateway_with_clock, key, "one", max_tokens=1).status_code == 200
    database_with_clock.show_time(MIDNIGHT - timedelta(seconds=1))
    with ThreadPoolExecutor() as threads:
        with database_with_clock.locked(LOCK_PLATFORM, 0):
            waiting = threads.submit(
                post,
                gateway_with_clock,
                key,
                "one two three",
                max_tokens=17,
            )
            wait_for_blocked(database_with_clock, 1)
            database_with_clock.show_time(MIDNIGHT + timedelta(seconds=1))
        assert waiting.result().status_code == 200

    admitted = database_with_clock.query(
        "SELECT admitted_at FROM usage WHERE team = $1 ORDER BY admitted_at",
        "patient",
    )
    assert [at - MIDNIGHT for (at,) in admitted] == [
        timedelta(seconds=-59),
        timedelta(seconds=1),
    ]


def test_a_refusal_says_if_the_tokens_have_been_counted(
    database_with_clock: DatabaseWithClock,
    gateway_with_clock: httpx2.Client,
) -> None:
    key = database_with_clock.new_team("told", tokens_per_day=20)
    database_with_clock.show_time(NOON)

    def told(content: str, longest: int) -> str:
        answer = post(gateway_with_clock, key, content, max_tokens=longest)
        return answer.json()["error"]["message"]

    assert "answer need at least 21 tokens" in told("one", 20)
    assert "answer need 21 tokens" in told("one two three", 18)
    assert post(gateway_with_clock, key, "one", max_tokens=1).status_code == 200
    assert "2 are used or reserved and the request needs at least 20" in told("one", 19)
    assert "2 are used or reserved and the request needs 19" in told("1 2 3", 16)


def test_the_limit_with_the_longest_wait_is_named(
    database_with_clock: DatabaseWithClock,
    gateway_with_clock: httpx2.Client,
) -> None:
    key = database_with_clock.new_team("both", requests_per_minute=1, tokens_per_day=11)
    names: list[tuple[int, str, str]] = []
    for before_midnight in (3600, 10):
        database_with_clock.show_time(MIDNIGHT - timedelta(seconds=before_midnight))
        assert post(gateway_with_clock, key, "one", max_tokens=1).status_code == 200
        refused = post(gateway_with_clock, key, "one", max_tokens=10)
        names.append(refusal(refused))

    assert names == [
        (429, "tokens_per_day_reached", "3600"),
        (429, "requests_per_minute_reached", "60"),
    ]


def test_a_refused_request_leaves_no_row_and_takes_no_place(
    database: Database,
    gateways: list[httpx2.Client],
) -> None:
    key = database.new_team("refused", requests_per_minute=1, tokens_per_day=30)
    gateway = gateways[0]

    statuses = [
        post(gateway, key, top_k=5).status_code,
        post(gateway, key, model="another").status_code,
        post(gateway, key, max_tokens=5000).status_code,
        post(gateway, key, "x" * 200_000).status_code,
        post(gateway, key, "word " * 4096).status_code,
        post(gateway, key, "one", max_tokens=30).status_code,
    ]

    assert statuses == [400, 404, 400, 413, 400, 400]
    assert database.rows("refused") == []
    assert post(gateway, key, "one", max_tokens=29).status_code == 200
    assert [post(gateway, key, max_tokens=1).status_code for _ in range(3)] == [429] * 3
    assert len(database.rows("refused")) == 1


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("content", "row"),
    [
        ("one two", Row("complete", Tokens(2, 2), is_estimated=False)),
        ("unreported", Row("complete", Tokens(1, 9), is_estimated=True)),
        ("crash", Row("failed", Tokens(1, 9), is_estimated=True)),
        ("status 500", Row("failed", Tokens(2, 9), is_estimated=True)),
    ],
)
def test_a_request_is_charged_its_real_usage_or_the_whole_reservation(
    database: Database,
    gateways: list[httpx2.Client],
    content: str,
    row: Row,
    mode: dict[str, object],
) -> None:
    team = f"charged-{uuid4()}"
    key = database.new_team(team)

    post(gateways[0], key, content, max_tokens=9, **mode)

    assert database.rows(team) == [row]


def test_a_hang_up_is_charged_in_full(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
) -> None:
    key = database.new_team("hang-up")
    with gateways[0].stream(
        "POST",
        "/v1/chat/completions",
        json=ask("stall", stream=True, max_tokens=9),
        headers={"Authorization": f"Bearer {key.text}"},
    ) as answer:
        pieces = answer.iter_text()
        assert next(pieces).startswith("data: ")
        assert database.rows("hang-up") == [
            Row("running", Tokens(1, 9), is_estimated=True),
        ]

    wait_for_open_calls(model, 0)
    wait_for_rows(
        database,
        "hang-up",
        [Row("hung_up", Tokens(1, 9), is_estimated=True)],
    )


def test_a_hang_up_during_the_reservation_leaves_no_running_row(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
) -> None:
    key = database.new_team("impatient")
    with (
        database.locked(LOCK_PLATFORM, 0),
        httpx2.Client(
            base_url=gateways[0].base_url,
            trust_env=False,
            timeout=1.5,
        ) as impatient,
        ThreadPoolExecutor() as threads,
    ):
        asked = threads.submit(post, impatient, key)
        wait_for_blocked(database, 1)
        assert isinstance(asked.exception(), httpx2.ReadTimeout)
        wait_for_blocked(database, 0)

    assert database.rows("impatient") == []
    assert model.get("/calls").json()["received"] == []


@pytest.mark.parametrize("first", range(3))
def test_two_settlements_and_a_clean_up_at_the_same_moment_settle_once(
    database_with_clock: DatabaseWithClock,
    first: int,
) -> None:
    team = f"twice-{first}"
    caller = Caller(database_with_clock.new_team(team).id, team)
    url = database_with_clock.url
    reservation = uuid4()
    database_with_clock.show_time(NOON)
    use_store(
        url,
        lambda store: store.reserve(reservation, caller, CHOICE, Tokens(10, 20)),
    )
    database_with_clock.show_time(NOON + timedelta(hours=2))
    actions: list[Action] = [
        lambda store: store.settle(reservation, REAL),
        lambda store: store.settle(reservation, UNKNOWN),
        lambda store: store.clean_up(),
    ]

    with ThreadPoolExecutor() as threads:
        with database_with_clock.locked(LOCK_USAGE_OF_TEAM, team):
            started = [
                threads.submit(use_store, url, action)
                for action in (*actions[first:], *actions[:first])
            ]
            wait_for_blocked(database_with_clock, 3)
        for each in started:
            each.result()
    settled = database_with_clock.rows(team)
    use_store(url, lambda store: store.settle(reservation, REAL))

    assert database_with_clock.rows(team) == settled
    assert settled[0] in {
        Row("complete", Tokens(3, 4), is_estimated=False),
        Row("hung_up", Tokens(10, 20), is_estimated=True),
        Row("abandoned", Tokens(10, 20), is_estimated=True),
    }


def test_an_answer_that_comes_after_the_clean_up_changes_nothing(
    database_with_clock: DatabaseWithClock,
    gateway_with_clock: httpx2.Client,
    model: httpx2.Client,
) -> None:
    key = database_with_clock.new_team("late")
    database_with_clock.show_time(NOON)
    with ThreadPoolExecutor() as threads:
        running = threads.submit(post, gateway_with_clock, key, "hold", max_tokens=9)
        try:
            wait_for_open_calls(model, 1)
            database_with_clock.show_time(NOON + timedelta(minutes=60))
            clean_up(database_with_clock)
            assert [row.status for row in database_with_clock.rows("late")] == [
                "running",
            ]
            database_with_clock.show_time(NOON + timedelta(minutes=60, seconds=1))
            clean_up(database_with_clock)
        finally:
            model.post("/release")

    assert running.result().status_code == 200
    assert database_with_clock.rows("late") == [
        Row("abandoned", Tokens(1, 9), is_estimated=True),
    ]


@pytest.mark.parametrize("stage", STAGES, ids=lambda stage: stage.name)
def test_a_gateway_killed_at_any_stage_leaves_nothing_uncharged(
    database_with_clock: DatabaseWithClock,
    launch_with_clock: Launch,
    model: httpx2.Client,
    stage: Stage,
) -> None:
    key = database_with_clock.new_team(stage.name, tokens_per_day=20)
    database_with_clock.show_time(NOON)
    with (
        ThreadPoolExecutor() as threads,
        ExitStack() as locks,
        launch_with_clock(stage.name) as gateway,
    ):
        if stage.name == "reserving":
            locks.enter_context(database_with_clock.locked(LOCK_PLATFORM, 0))
        asked = threads.submit(
            post,
            gateway.client,
            key,
            stage.content,
            max_tokens=9,
            stream=stage.name == "streaming",
        )
        if stage.name != "reserving":
            wait_for_open_calls(model, 1)
        if stage.name == "settling":
            locks.enter_context(
                database_with_clock.locked(LOCK_USAGE_OF_TEAM, stage.name),
            )
            model.post("/release")
        if stage.name in {"reserving", "settling"}:
            wait_for_blocked(database_with_clock, 1)
        gateway.process.kill()
        assert isinstance(asked.exception(), httpx2.TransportError)
    wait_for_blocked(database_with_clock, 0)
    wait_for_rows(database_with_clock, stage.name, stage.left)

    database_with_clock.show_time(NOON + timedelta(minutes=61))
    settled = [
        row._replace(status="abandoned") if row.status == "running" else row
        for row in stage.left
    ]
    room = 20 - sum(sum(row.tokens) for row in stage.left)
    with launch_with_clock(stage.name) as gateway:
        wait_for_rows(database_with_clock, stage.name, settled)
        too_long = post(gateway.client, key, "one", max_tokens=room)
        fitting = post(gateway.client, key, "one", max_tokens=room - 1)
        database_with_clock.make_slots_older()
        database_with_clock.wait_for_chats(running=0, waiting=0)
    assert too_long.status_code == (429 if stage.left else 400)
    assert fitting.status_code == 200


def test_a_gateway_told_to_stop_finishes_and_settles_its_streams(
    database: Database,
    launch: Launch,
    model: httpx2.Client,
) -> None:
    key = database.new_team("stopped")
    with ThreadPoolExecutor() as threads, launch("stopped") as gateway:
        asked = threads.submit(post, gateway.client, key, "hold", stream=True)
        try:
            wait_for_open_calls(model, 1)
            gateway.process.terminate()
            time.sleep(0.5)
            metrics = httpx2.get(gateway.metrics_url, trust_env=False)
            assert metrics.status_code == 200
        finally:
            model.post("/release")
        assert events(asked.result())[-1] == "[DONE]"
        assert gateway.process.wait(timeout=20) is not None

    assert database.rows("stopped") == [
        Row("complete", Tokens(1, 1), is_estimated=False),
    ]


@pytest.mark.parametrize(("down", "up"), [("stop", "start"), ("pause", "unpause")])
def test_a_stream_finishes_when_the_database_goes_away(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    down: str,
    up: str,
) -> None:
    team = f"stream-{down}"
    key = database.new_team(team)
    with ThreadPoolExecutor() as threads:
        streaming = threads.submit(
            post,
            gateways[0],
            key,
            "hold",
            stream=True,
            max_tokens=9,
        )
        wait_for_open_calls(model, 1)
        database.tell(down)
        try:
            model.post("/release")
            assert events(streaming.result())[-1] == "[DONE]"
        finally:
            database.tell(up)
            database.wait_until_prepared()

    [row] = database.rows(team)
    assert row in {
        Row("running", Tokens(1, 9), is_estimated=True),
        Row("complete", Tokens(1, 1), is_estimated=False),
    }
    if down == "stop":
        assert row.is_estimated


@pytest.mark.parametrize(("down", "up"), [("stop", "start"), ("pause", "unpause")])
def test_no_request_gets_in_when_the_database_goes_away_before_the_reservation(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    down: str,
    up: str,
) -> None:
    team = f"unreserved-{down}"
    key = database.new_team(team)
    with ThreadPoolExecutor(12) as threads:
        asked = [
            threads.submit(post, client, key, "uncounted") for client in gateways * 6
        ]
        wait_for_open_calls(model, 12)
        database.tell(down)
        try:
            released_at = time.monotonic()
            model.post("/release")
            answers = [each.result() for each in asked]
            waited = time.monotonic() - released_at
        finally:
            database.tell(up)
            database.wait_until_prepared()

    assert {(each.status_code, error_code(each)) for each in answers} == {
        (503, "quotas_unavailable"),
    }
    assert waited < LONGEST_CHECK_SECONDS
    wait_for_blocked(database, 0)
    assert database.rows(team) == []
    assert [post(client, key).status_code for client in gateways] == [200, 200]


def test_a_row_is_deleted_after_thirty_days(
    database_with_clock: DatabaseWithClock,
    gateway_with_clock: httpx2.Client,
) -> None:
    key = database_with_clock.new_team("old")
    database_with_clock.show_time(NOON)
    assert post(gateway_with_clock, key).status_code == 200
    kept: list[int] = []
    for seconds in (0, 1):
        database_with_clock.show_time(NOON + timedelta(days=30, seconds=seconds))
        clean_up(database_with_clock)
        kept.append(len(database_with_clock.rows("old")))

    assert kept == [1, 0]


def test_the_usage_log_has_only_the_planned_fields_and_no_text(
    database: Database,
    gateways: list[httpx2.Client],
    log_folder: Path,
) -> None:
    key = database.new_team("private", tokens_per_day=2000)
    for content in ("", "status 400", "status 500", "crash", "unreported"):
        for mode in MODES:
            post(gateways[0], key, f"{content} {MARKER}", max_tokens=9, **mode)
    assert post(gateways[0], key, MARKER, max_tokens=2000).status_code == 400
    assert post(gateways[0], key, f"{MARKER} " * 1950, max_tokens=9).status_code == 429

    columns = database.query(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = $1 ORDER BY ordinal_position",
        "usage",
    )
    assert [name for (name,) in columns] == [
        "id",
        "admitted_at",
        "team",
        "key_id",
        "version",
        "status",
        "prompt_tokens",
        "answer_tokens",
        "is_estimated",
        "seconds_to_first_byte",
        "seconds_total",
    ]
    assert len(database.rows("private")) == 10
    texts = [database.dump(), database.tell("logs")]
    texts += [log.read_text() for log in log_folder.iterdir()]
    assert key.id in texts[0]
    assert [MARKER in text for text in texts] == [False] * len(texts)
