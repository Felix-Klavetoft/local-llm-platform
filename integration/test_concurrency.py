import signal
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import timedelta
from itertools import islice
from uuid import UUID, uuid4
lazy import socket
lazy from collections.abc import Callable, Generator, Iterator

import httpx2
import pytest

from integration.parts import UNLIMITED, Database, Launch
from integration.test_quotas import (
    CHOICE,
    LOCK_PLATFORM,
    post,
    refusal,
    use_store,
    wait_for_blocked,
)
from local_llm_platform.keys.quotas import (
    BUSY_SECONDS,
    LOST_AFTER,
    Caller,
    PlatformFullError,
    Tokens,
)
from tests.test_gateway import (
    ask,
    chat_calls,
    error_code,
    open_chat,
    wait_for_open_calls,
)
lazy from integration.parts import Gateway, Key
lazy from local_llm_platform.keys.store import TeamStore

type LimitPlatform = Callable[[int, int], None]

LONGER_THAN_A_ROUND_SECONDS = 6
CONNECTIONS_OF_A_GATEWAY = 10
LONGEST_SCRAPE_SECONDS = 8


@pytest.fixture
def limit_platform(
    database: Database,
    gateways: list[httpx2.Client],
) -> Iterator[LimitPlatform]:
    assert gateways
    database.make_slots_older()
    database.wait_for_chats(running=0, waiting=0)
    database.query("DELETE FROM turned_away")
    yield database.limit_platform
    database.limit_platform(UNLIMITED, UNLIMITED)


def chats_in_metrics(running: Gateway) -> dict[str, float]:
    response = httpx2.get(running.metrics_url, trust_env=False, timeout=30)
    assert response.status_code == 200
    assert "# TYPE llm_gateway_requests_total counter" in response.text
    lines = [each.split(" ") for each in response.text.splitlines()]
    return {
        name: float(value)
        for name, value, *more in lines
        if name.startswith("llm_platform_") and not more
    }


def platform_metrics(
    *,
    running: int,
    waiting: int,
    waiting_limit: int,
) -> dict[str, float]:
    return {
        "llm_platform_running_chats": running,
        "llm_platform_waiting_chats": waiting,
        "llm_platform_waiting_chats_limit": waiting_limit,
    }


def messages(model: httpx2.Client) -> list[str]:
    return [call["body"]["messages"][0]["content"] for call in chat_calls(model)]


async def wait_as_told(store: TeamStore) -> None:
    async with store.connection() as connection:
        await connection.execute(
            "UPDATE turned_away SET told_at = told_at - $1::interval",
            timedelta(seconds=BUSY_SECONDS),
        )


def test_many_teams_at_once_in_two_gateways_never_pass_the_platform_limit(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(3, 5)
    keys = [database.new_team(f"crowd-{number}") for number in range(10)]

    with ThreadPoolExecutor(40) as threads:
        asked = [
            threads.submit(post, client, key, "hold")
            for client in gateways * 2
            for key in keys
        ]
        try:
            first = islice(as_completed(asked, timeout=20), 32)
            refused = {refusal(each.result()) for each in first}
            database.wait_for_chats(running=3, waiting=5)
            wait_for_open_calls(model, 3)
        finally:
            model.post("/release")

    assert refused == {(503, "platform_full", "5")}
    statuses = [each.result().status_code for each in asked]
    assert sorted(statuses) == [200] * 8 + [503] * 32


@contextmanager
def unfinished_chat(gateway: httpx2.Client, key: Key) -> Generator[socket.socket]:
    waits = b"Expect: 100-continue\r\n"
    with open_chat(gateway, ask(), 9, key.text, waits) as client:
        assert client.recv(25) == b"HTTP/1.1 100 Continue\r\n\r\n"
        yield client


@pytest.mark.parametrize(
    ("limit_of_the_team", "limits_of_the_platform"),
    [(2, (50, 50)), (UNLIMITED, (1, 1))],
)
def test_a_team_fills_only_its_own_part_of_a_gateway_with_unfinished_chats(
    database: Database,
    gateways: list[httpx2.Client],
    limit_platform: LimitPlatform,
    limit_of_the_team: int,
    limits_of_the_platform: tuple[int, int],
) -> None:
    limit_platform(*limits_of_the_platform)
    name = f"unfinished-{limit_of_the_team}"
    key = database.new_team(name, concurrent_requests=limit_of_the_team)
    other = database.new_team(f"beside-{name}")
    gateway, other_gateway = gateways

    with unfinished_chat(gateway, key) as first, unfinished_chat(gateway, key):
        refused = post(gateway, key)
        assert refusal(refused) == (429, "concurrent_requests_reached", "5")
        assert refused.json()["error"]["message"] == (
            "2 chats of the team are still on their way in at this gateway, "
            "and it takes no more at once, try again in 5 seconds"
        )
        assert post(gateway, other).status_code == 200
        assert post(other_gateway, key).status_code == 200
        first.sendall(b" " * 9)
        assert first.recv(12) == b"HTTP/1.1 200"
        assert post(gateway, key).status_code == 200


def test_waiting_chats_get_in_by_turn_and_hold_no_connection(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    limit_platform: LimitPlatform,
) -> None:
    waiting = 2 * (CONNECTIONS_OF_A_GATEWAY + 1)
    limit_platform(1, waiting)
    keys = [database.new_team(f"line-{number}") for number in range(3)]

    with ThreadPoolExecutor(waiting + 1) as threads:
        asked: list[Future[httpx2.Response]] = []
        try:
            for number in range(waiting + 1):
                client, key = gateways[number % 2], keys[number % 3]
                asked.append(threads.submit(post, client, key, f"hold {number}"))
                database.wait_for_chats(running=1, waiting=number)
            assert sum(len(database.rows(f"line-{each}")) for each in range(3)) == 1
        finally:
            model.post("/release")

    assert [each.result().status_code for each in asked] == [200] * (waiting + 1)
    assert messages(model) == [f"hold {number}" for number in range(waiting + 1)]


def test_chats_that_come_back_after_they_were_lost_wait_as_new_ones(
    database: Database,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(1, 2)
    caller = Caller(database.new_team("came-back").id, "came-back")

    async def ask_in_turn(store: TeamStore) -> None:
        async def gets_in(chat: UUID) -> bool:
            return await store.reserve(chat, caller, CHOICE, Tokens(1, 1))

        running, back, back_too_late, new = (uuid4() for _ in range(4))
        assert await gets_in(running)
        assert not await gets_in(back)
        assert not await gets_in(back_too_late)
        async with store.connection() as connection:
            await connection.execute(
                "UPDATE queue SET seen_at = seen_at - $1::interval",
                LOST_AFTER,
            )
        await store.keep_place(back)
        assert not await gets_in(new)
        assert not await gets_in(back)
        with pytest.raises(PlatformFullError):
            await gets_in(back_too_late)

        await store.free_slot(running)
        assert not await gets_in(back)
        assert await gets_in(new)

    use_store(database.url, ask_in_turn)


def test_a_slot_that_was_just_freed_makes_room_in_a_full_queue(
    database: Database,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(1, 1)
    caller = Caller(database.new_team("just-freed").id, "just-freed")

    async def ask_in_turn(store: TeamStore) -> None:
        async def gets_in(chat: UUID) -> bool:
            return await store.reserve(chat, caller, CHOICE, Tokens(1, 1))

        running, waiting, new, too_many = (uuid4() for _ in range(4))
        assert await gets_in(running)
        assert not await gets_in(waiting)
        await store.free_slot(running)
        assert not await gets_in(new)
        with pytest.raises(PlatformFullError):
            await gets_in(too_many)
        assert await gets_in(waiting)

    use_store(database.url, ask_in_turn)


def test_a_client_that_was_turned_away_gets_a_place_before_clients_that_come_later(
    database: Database,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(1, 1)
    busy = Caller(database.new_team("busy").id, "busy")
    patient = Caller(database.new_team("patient").id, "patient")

    async def ask_in_turn(store: TeamStore) -> None:
        async def gets_in(chat: UUID, caller: Caller = busy) -> bool:
            return await store.reserve(chat, caller, CHOICE, Tokens(1, 1))

        running, waiting, later = (uuid4() for _ in range(3))
        assert await gets_in(running)
        assert not await gets_in(waiting)
        with pytest.raises(PlatformFullError):
            await gets_in(uuid4(), patient)

        await store.free_slot(running)
        with pytest.raises(PlatformFullError):
            await gets_in(uuid4())
        assert await gets_in(waiting)
        assert (await store.count_chats()).waiting == 1
        await wait_as_told(store)
        assert not await gets_in(later, patient)

        await store.free_slot(waiting)
        assert await gets_in(later, patient)
        assert not await gets_in(uuid4())

    use_store(database.url, ask_in_turn)


def test_a_client_that_comes_back_too_late_goes_behind_one_that_was_refused_later(
    database: Database,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(1, 1)
    names = ("busy", "late", "on-time")
    busy, late, on_time = (Caller(database.new_team(name).id, name) for name in names)

    async def ask_in_turn(store: TeamStore) -> None:
        async def gets_in(chat: UUID, caller: Caller) -> bool:
            return await store.reserve(chat, caller, CHOICE, Tokens(1, 1))

        async def is_refused(caller: Caller) -> None:
            with pytest.raises(PlatformFullError):
                await gets_in(uuid4(), caller)

        waiting = uuid4()
        assert await gets_in(uuid4(), busy)
        assert not await gets_in(waiting, busy)
        await is_refused(late)
        async with store.connection() as connection:
            await connection.execute("DELETE FROM queue WHERE id = $1", waiting)
        await wait_as_told(store)
        await is_refused(on_time)
        await wait_as_told(store)
        await is_refused(late)

        assert not await gets_in(uuid4(), on_time)

    use_store(database.url, ask_in_turn)


@pytest.mark.parametrize("reason", ["revoked", "hung up"])
def test_a_waiting_chat_that_may_not_start_leaves_the_queue(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    limit_platform: LimitPlatform,
    reason: str,
) -> None:
    limit_platform(1, 1)
    team = f"left-{reason.replace(' ', '-')}"
    first = database.new_team("stays")
    second = database.new_team(team, concurrent_requests=1)
    with ThreadPoolExecutor() as threads:
        running = threads.submit(post, gateways[0], first, "hold")
        try:
            wait_for_open_calls(model, 1)
            with httpx2.Client(
                base_url=gateways[1].base_url,
                trust_env=False,
                timeout=30 if reason == "revoked" else 2,
            ) as client:
                left = threads.submit(post, client, second)
                database.wait_for_chats(running=1, waiting=1)
                assert refusal(post(gateways[0], second)) == (
                    429,
                    "concurrent_requests_reached",
                    "5",
                )
                if reason == "revoked":
                    database.command("revoke", second.id)
                    assert error_code(left.result()) == "invalid_api_key"
                else:
                    assert isinstance(left.exception(), httpx2.ReadTimeout)
            database.wait_for_chats(
                running=1,
                waiting=0,
                seconds=LOST_AFTER.total_seconds() - 1,
            )
        finally:
            model.post("/release")
        assert running.result().status_code == 200

    assert database.rows(team) == []
    assert messages(model) == ["hold"]


def test_a_slot_is_taken_until_the_model_server_says_that_the_chat_ended(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(4, 4)
    key = database.new_team("lingering", concurrent_requests=1)
    with gateways[0].stream(
        "POST",
        "/v1/chat/completions",
        json=ask("linger", stream=True),
        headers={"Authorization": f"Bearer {key.text}"},
    ) as answer:
        assert next(answer.iter_text()).startswith("data: ")
    wait_for_open_calls(model, 0)
    database.make_slots_older()

    for status in (200, 500):
        model.put(f"/status-of-generations/{status}")
        time.sleep(LONGER_THAN_A_ROUND_SECONDS)
        assert [refusal(post(each, key)) for each in gateways] == [
            (429, "concurrent_requests_reached", "5"),
        ] * 2
        model.post("/release")
    [row] = database.rows("lingering")
    assert row.status == "hung_up"

    model.put("/status-of-generations/200")
    database.wait_for_chats(running=0, waiting=0)
    assert post(gateways[1], key).status_code == 200


def test_the_slot_of_a_killed_gateway_is_free_when_its_chat_has_ended(
    database: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    launch: Launch,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(1, 2)
    key = database.new_team("killed")
    with ThreadPoolExecutor() as threads:
        with launch("killed") as gateway:
            lost = [threads.submit(post, gateway.client, key, "linger", stream=True)]
            database.wait_for_chats(running=1, waiting=0)
            lost.append(threads.submit(post, gateway.client, key, "one"))
            database.wait_for_chats(running=1, waiting=1)
            behind = threads.submit(post, gateways[0], key, "two")
            database.wait_for_chats(running=1, waiting=2)
            gateway.process.kill()
            for each in lost:
                assert isinstance(each.exception(), httpx2.TransportError)
        database.make_slots_older()
        try:
            time.sleep(LONGER_THAN_A_ROUND_SECONDS)
            assert messages(model) == ["linger"]
        finally:
            model.post("/release")
        assert behind.result().status_code == 200

    assert messages(model) == ["linger", "two"]


def test_a_gateway_that_freezes_while_it_decides_does_not_stop_the_others(
    database: Database,
    gateways: list[httpx2.Client],
    launch: Launch,
) -> None:
    assert sys.platform != "win32"
    key = database.new_team("frozen")
    other_team = database.new_team("not-frozen")
    with ThreadPoolExecutor() as threads, launch("frozen") as gateway:
        with database.locked(LOCK_PLATFORM, 0):
            frozen = threads.submit(post, gateway.client, key)
            wait_for_blocked(database, 1)
            gateway.process.send_signal(signal.SIGSTOP)
        try:
            assert post(gateways[0], other_team).status_code == 503
            time.sleep(LONGER_THAN_A_ROUND_SECONDS / 2)
            assert post(gateways[0], other_team).status_code == 200
        finally:
            gateway.process.kill()
        assert isinstance(frozen.exception(), httpx2.TransportError)


def test_every_gateway_reports_the_chats_on_the_platform_without_the_lock(
    database: Database,
    launch: Launch,
    limit_platform: LimitPlatform,
) -> None:
    limit_platform(1, 1)
    database.new_team("seen")
    with launch("seen-one") as one, launch("seen-two") as two:
        assert [chats_in_metrics(each) for each in (one, two)] == [
            platform_metrics(running=0, waiting=0, waiting_limit=1),
        ] * 2
        with database.locked(LOCK_PLATFORM, 0):
            database.query(
                "INSERT INTO slots (id, team) "
                "SELECT gen_random_uuid(), $1 FROM generate_series(1, 3)",
                "seen",
            )
            database.query(
                "INSERT INTO queue (id, team, seen_at) SELECT gen_random_uuid(), $1, "
                "clock_timestamp() - age * $2::interval FROM generate_series(0, 1) age",
                "seen",
                LOST_AFTER,
            )
            counted = [chats_in_metrics(each) for each in (one, two)]
        database.query("DELETE FROM slots WHERE team = $1", "seen")

    assert counted == [platform_metrics(running=3, waiting=1, waiting_limit=1)] * 2


@pytest.mark.parametrize(("down", "up"), [("stop", "start"), ("pause", "unpause")])
def test_the_metrics_answer_without_the_platforms_chats_while_the_database_is_away(
    database: Database,
    launch: Launch,
    down: str,
    up: str,
) -> None:
    with launch(f"metrics-{down}") as running:
        assert len(chats_in_metrics(running)) == 3
        database.tell(down)
        try:
            asked_at = time.monotonic()
            assert chats_in_metrics(running) == {}
            assert time.monotonic() - asked_at < LONGEST_SCRAPE_SECONDS
        finally:
            database.tell(up)
            database.wait_until_prepared()
        assert len(chats_in_metrics(running)) == 3
