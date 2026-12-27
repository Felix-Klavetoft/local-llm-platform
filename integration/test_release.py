import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import cycle, islice
from typing import TYPE_CHECKING

import asyncpg
import pytest

from integration.parts import UNLIMITED, Database
from integration.test_concurrency import messages
from integration.test_quotas import VERSION as FIRST
from integration.test_quotas import post
from local_llm_platform.keys.quotas import LOST_AFTER
from tests.fake_model import CANDIDATE, EXTRA_TOKENS
from tests.test_gateway import chat_calls, wait_for_open_calls

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx2

CHATS = 600
SHOW = (
    "SELECT owner, phase, active_version, candidate_version, candidate_share, "
    "previous_version FROM release WHERE owner >= $1"
)
SHIFT = (
    "UPDATE release SET written_by = $1, phase = $2, "
    "candidate_version = $3, candidate_share = $4 RETURNING owner"
)
PLACES = (
    "SELECT id, place FROM queue "
    "WHERE seen_at > clock_timestamp() - $1::interval ORDER BY place"
)
TAKE_OVER = "UPDATE release SET written_by = owner + $1 RETURNING owner"


def shown(database: Database) -> tuple[object, ...]:
    return tuple(database.query(SHOW, 0)[0])


def shift(database: Database, share: int) -> None:
    phase = "shifting" if share else "testing"
    database.query(SHIFT, shown(database)[0], phase, CANDIDATE, share)


def roll_back(database: Database) -> None:
    database.query(SHIFT, shown(database)[0], "steady", None, 0)


@pytest.fixture
def released(database: Database) -> Iterator[Database]:
    yield database
    roll_back(database)


@pytest.mark.parametrize(
    ("share", "fewest", "most"),
    [(0, 0, 0), (10, 20, 110), (50, 230, 370), (100, CHATS, CHATS)],
)
def test_two_gateways_hold_the_share_over_many_chats(
    released: Database,
    gateways: list[httpx2.Client],
    share: int,
    fewest: int,
    most: int,
) -> None:
    team = f"share-{share}"
    key = released.new_team(team)
    shift(released, share)

    with ThreadPoolExecutor(8) as threads:
        asked = [
            threads.submit(post, client, key)
            for client in islice(cycle(gateways), CHATS)
        ]

    assert {each.result().status_code for each in asked} == {200}
    versions = Counter(
        version
        for (version,) in released.query(
            "SELECT version FROM usage WHERE team = $1",
            team,
        )
    )
    assert versions.keys() <= {FIRST, CANDIDATE}
    assert versions.total() == CHATS
    assert fewest <= versions[CANDIDATE] <= most


@pytest.mark.parametrize("is_rolled_back", [False, True])
def test_chats_that_wait_follow_the_row_and_keep_their_places(
    released: Database,
    gateways: list[httpx2.Client],
    model: httpx2.Client,
    *,
    is_rolled_back: bool,
) -> None:
    released.make_slots_older()
    released.wait_for_chats(running=0, waiting=0)
    released.limit_platform(1, 2)
    team = "back" if is_rolled_back else "over"
    key = released.new_team(team)
    shift(released, 0)
    model.put(f"/hanging-version/{CANDIDATE}")

    try:
        with ThreadPoolExecutor() as threads:
            asked = [threads.submit(post, gateways[0], key, "hold")]
            released.wait_for_chats(running=1, waiting=0)
            for waiting, words in enumerate(("cut two", "cut two three"), 1):
                client = gateways[waiting % 2]
                asked.append(threads.submit(post, client, key, words, stream=True))
                released.wait_for_chats(running=1, waiting=waiting)
            places = released.query(PLACES, LOST_AFTER)
            shift(released, 100)
            wait_for_open_calls(model, 3)
            time.sleep(LOST_AFTER.total_seconds() + 1)
            assert released.query(PLACES, LOST_AFTER) == places
            if is_rolled_back:
                roll_back(released)
                wait_for_open_calls(model, 1)
            model.post("/release")
    finally:
        released.limit_platform(UNLIMITED, UNLIMITED)

    version = FIRST if is_rolled_back else CANDIDATE
    assert [each.result().status_code for each in asked] == [200] * 3
    assert messages(model) == ["hold", "cut two", "cut two three"]
    assert [call["version"] for call in chat_calls(model)] == [FIRST, version, version]
    counted = [row.tokens.prompt for row in released.rows(team)[1:]]
    extra = EXTRA_TOKENS.get(version, 0)
    assert counted == [2 + extra, 3 + extra]


def test_a_change_from_an_old_owner_or_from_nobody_is_refused(
    released: Database,
) -> None:
    [[old]] = released.query(TAKE_OVER, 1)
    [[new]] = released.query(TAKE_OVER, 1)
    assert new == old + 1
    before = shown(released)

    for writer in (old, None):
        with pytest.raises(asyncpg.RaiseError):
            released.query(SHIFT, writer, "shifting", CANDIDATE, 50)

    assert shown(released) == before
    released.query(SHIFT, new, "shifting", CANDIDATE, 50)
    assert shown(released) == (new, "shifting", FIRST, CANDIDATE, 50, None)


def test_prepare_adds_the_release_to_an_older_database_and_then_leaves_it(
    released: Database,
    gateways: list[httpx2.Client],
) -> None:
    key = released.new_team("older")
    assert post(gateways[0], key).status_code == 200
    released.query("DROP TABLE release")

    released.wait_until_prepared()

    assert shown(released) == (0, "steady", FIRST, None, 0, None)
    assert post(gateways[0], key).status_code == 200
    assert len(released.rows("older")) == 2

    shift(released, 50)
    changed = shown(released)
    released.wait_until_prepared()
    assert shown(released) == changed
