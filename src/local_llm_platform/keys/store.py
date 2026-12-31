import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated

import asyncpg
from pydantic import AnyUrl, Secret, UrlConstraints

from local_llm_platform.keys.quotas import (
    ABANDONED_AFTER,
    ASK_AFTER,
    KEEPS_TURN_FOR,
    KEPT_FOR,
    LOST_AFTER,
    TOLD_TO_WAIT,
    Caller,
    KeyRevokedError,
    KnownCaller,
    Limits,
    OverWholeQuotaError,
    PlatformChats,
    PlatformFullError,
    PlatformLimits,
    PlatformLoad,
    QuotaReachedError,
    ReleaseChangedError,
    Settlement,
    Standing,
    Tokens,
    Usage,
    check_quota,
    gets_slot,
)
from local_llm_platform.releases.state import Choice, Release

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from uuid import UUID

    from asyncpg.pool import PoolConnectionProxy

DATABASE_SECONDS = 2
LONGEST_PAUSE = "3s"
DATABASE_ERRORS = (
    OSError,
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    asyncpg.InternalClientError,
)

FIND_CALLER = """
SELECT
    keys.id, keys.team,
    least(
        teams.concurrent_requests,
        platform.concurrent_requests::bigint + platform.waiting_requests
    )
FROM keys JOIN teams ON teams.name = keys.team CROSS JOIN platform
WHERE hash = $1 AND revoked_at IS NULL
"""

FIND_RELEASE = "SELECT active_version, candidate_version, candidate_share FROM release"

LOCK_PLATFORM = """
SELECT concurrent_requests, waiting_requests FROM platform FOR NO KEY UPDATE
"""

DROP_LOST_AND_FIND_LIMITS = """
WITH lost AS (
    DELETE FROM queue WHERE seen_at < clock_timestamp() - $2::interval
), stayed_away AS (
    DELETE FROM turned_away WHERE told_at < clock_timestamp() - $3::interval
)
SELECT requests_per_minute, tokens_per_day, concurrent_requests
FROM teams WHERE name = $1
"""

FIND_LIMITS_AND_COUNT_CHATS = """
SELECT
    requests_per_minute, tokens_per_day, concurrent_requests,
    (
        SELECT count(*) FROM slots WHERE team = $1
    ) + (
        SELECT count(*) FROM queue
        WHERE team = $1 AND seen_at >= clock_timestamp() - $2::interval
    )
FROM teams WHERE name = $1
"""

COUNT_USAGE = """
SELECT
    EXISTS (SELECT FROM keys WHERE id = $3 AND revoked_at IS NULL) AS has_key,
    (
        SELECT (active_version, candidate_version, candidate_share)
            IS NOT DISTINCT FROM ($5::text, $6::text, $7::integer)
        FROM release
    ) AS is_same_release,
    checked_at,
    (
        SELECT ceil(
            extract(epoch FROM admitted_at + interval '60 seconds' - checked_at)
        )
        FROM usage
        WHERE team = $1 AND admitted_at > checked_at - interval '60 seconds'
        ORDER BY admitted_at DESC OFFSET $2::integer - 1 LIMIT 1
    )::integer AS seconds_to_next_request,
    (
        SELECT coalesce(sum(prompt_tokens::bigint + answer_tokens), 0)
        FROM usage
        WHERE team = $1 AND admitted_at >= midnight
            AND admitted_at < midnight + interval '24 hours'
    )::bigint AS tokens_today,
    ceil(
        extract(epoch FROM midnight + interval '24 hours' - checked_at)
    )::integer AS seconds_to_midnight,
    (
        SELECT count(*) FROM slots WHERE team = $1
    ) + (
        SELECT count(*) FROM queue WHERE team = $1 AND id <> $4
    ) AS chats_now
FROM (
    SELECT
        statement_timestamp() AS checked_at,
        date_trunc('day', statement_timestamp(), 'UTC') AS midnight
)
"""

LET_IN = """
WITH reserved AS (
    INSERT INTO usage
        (id, admitted_at, team, key_id, version, prompt_tokens, answer_tokens)
    VALUES ($1, $2, $3, $4, $5, $6, $7)
), left_queue AS (
    DELETE FROM queue WHERE id = $1
)
INSERT INTO slots (id, team) VALUES ($1, $3)
"""

COUNT_PLATFORM = """
WITH came_back AS (
    SELECT turn FROM turned_away
    WHERE key_id = $2 AND told_at < clock_timestamp() - $3::interval
)
SELECT
    EXISTS (SELECT FROM came_back) AS has_turn,
    (SELECT count(*) FROM slots) AS running,
    count(*) FILTER (WHERE (place < own_place) IS NOT FALSE) AS waiting_before,
    count(own_place) > 0 AS is_in_queue,
    EXISTS (
        SELECT FROM turned_away
        WHERE (turn < (SELECT turn FROM came_back)) IS NOT FALSE
    ) AS is_place_kept
FROM queue, (SELECT (SELECT place FROM queue WHERE id = $1) AS own_place)
"""

TURN_AWAY = """
INSERT INTO turned_away (key_id) VALUES ($1)
ON CONFLICT (key_id) DO UPDATE SET told_at = clock_timestamp()
WHERE turned_away.told_at < clock_timestamp() - $2::interval
"""

TAKE_TURN = "DELETE FROM turned_away WHERE key_id = $1"

COUNT_CHATS = """
SELECT
    (SELECT count(*) FROM slots),
    count(*) + (
        SELECT EXISTS (
            SELECT FROM turned_away WHERE told_at >= clock_timestamp() - $2::interval
        )::integer
    ),
    (SELECT waiting_requests FROM platform)
FROM queue WHERE seen_at >= clock_timestamp() - $1::interval
"""

WAIT_IN_QUEUE = """
INSERT INTO queue (id, team) VALUES ($1, $2)
ON CONFLICT (id) DO UPDATE SET seen_at = clock_timestamp()
"""

KEEP_PLACE_AND_FIND_RELEASE = """
WITH kept AS (
    UPDATE queue SET seen_at = clock_timestamp()
    WHERE id = $1 AND seen_at >= clock_timestamp() - $2::interval
)
SELECT active_version, candidate_version, candidate_share FROM release
"""

LEAVE_QUEUE = "DELETE FROM queue WHERE id = $1"

SETTLE = """
WITH settled AS (
    UPDATE usage SET
        status = $2,
        prompt_tokens = coalesce($3, prompt_tokens),
        answer_tokens = coalesce($4, answer_tokens),
        is_estimated = $3::integer IS NULL,
        seconds_to_first_byte = $5,
        seconds_total = $6
    WHERE id = $1 AND status = 'running'
), left_queue AS (
    DELETE FROM queue WHERE id = $1
)
SELECT EXISTS (SELECT FROM slots WHERE id = $1)
"""

FREE_SLOT = "DELETE FROM slots WHERE id = $1"

FIND_OLD_SLOTS = (
    "SELECT id FROM slots WHERE taken_at < clock_timestamp() - $1::interval"
)

BE_THE_ONLY_CLEANER = (
    "SELECT pg_try_advisory_xact_lock(hashtext('local_llm_platform clean-up'))"
)

ABANDON = """
UPDATE usage SET status = 'abandoned'
WHERE status = 'running' AND admitted_at < now() - $1::interval
"""

DELETE_OLD = """
DELETE FROM usage WHERE id IN (
    SELECT id FROM usage WHERE admitted_at < now() - $1::interval LIMIT 10000
)
"""

DatabaseUrl = Secret[
    Annotated[
        AnyUrl,
        UrlConstraints(allowed_schemes=["postgresql"], host_required=True),
    ]
]


class DatabaseDownError(Exception):
    pass


def hash_key(key: str) -> bytes:
    return sha256(key.encode()).digest()


async def decide(
    connection: PoolConnectionProxy,
    reservation: UUID,
    caller: Caller,
    choice: Choice,
    tokens: Tokens,
) -> bool:
    [platform_row] = await connection.fetch(LOCK_PLATFORM)
    [team_row] = await connection.fetch(
        DROP_LOST_AND_FIND_LIMITS,
        caller.team,
        LOST_AFTER,
        KEEPS_TURN_FOR,
    )
    limits = Limits(*team_row)
    [(has_key, is_same_release, admitted_at, *counted)] = await connection.fetch(
        COUNT_USAGE,
        caller.team,
        limits.requests_per_minute,
        caller.key_id,
        reservation,
        *choice.release,
    )
    if not has_key:
        raise KeyRevokedError
    if not is_same_release:
        raise ReleaseChangedError
    check_quota(limits, Usage(*counted), tokens)
    [(has_turn, *counts)] = await connection.fetch(
        COUNT_PLATFORM,
        reservation,
        caller.key_id,
        TOLD_TO_WAIT,
    )
    load = PlatformLoad(*counts)
    is_let_in = gets_slot(PlatformLimits(*platform_row), load)
    if has_turn and not load.is_in_queue:
        await connection.execute(TAKE_TURN, caller.key_id)
    if not is_let_in:
        await connection.execute(WAIT_IN_QUEUE, reservation, caller.team)
        return False
    await connection.execute(
        LET_IN,
        reservation,
        admitted_at,
        caller.team,
        caller.key_id,
        choice.version,
        *tokens,
    )
    return True


class TeamStore:
    pool: asyncpg.Pool

    def __init__(self, url: str) -> None:
        self.url = url

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[None]:
        self.pool = await asyncpg.create_pool(
            self.url,
            min_size=0,
            server_settings={"idle_in_transaction_session_timeout": LONGEST_PAUSE},
        )
        try:
            yield
        finally:
            self.pool.terminate()

    @asynccontextmanager
    async def connection(self) -> AsyncGenerator[PoolConnectionProxy]:
        try:
            async with (
                asyncio.timeout(DATABASE_SECONDS),
                self.pool.acquire(timeout=DATABASE_SECONDS) as connection,
            ):
                yield connection
        except DATABASE_ERRORS as error:
            raise DatabaseDownError(type(error).__name__) from None

    async def find_caller(self, key: str) -> KnownCaller | None:
        async with self.connection() as connection:
            row = await connection.fetchrow(FIND_CALLER, hash_key(key))
        if row is None:
            return None
        key_id, team, most_arriving = row
        return KnownCaller(Caller(key_id, team), most_arriving)

    async def find_release(self) -> Release:
        async with self.connection() as connection:
            [row] = await connection.fetch(FIND_RELEASE)
        return Release(*row)

    async def find_standing(self, reservation: UUID, caller: Caller) -> Standing:
        async with self.connection() as connection:
            [release_row] = await connection.fetch(FIND_RELEASE)
            [(*team_row, chats_now)] = await connection.fetch(
                FIND_LIMITS_AND_COUNT_CHATS,
                caller.team,
                LOST_AFTER,
            )
            limits = Limits(*team_row)
            [(has_key, _, _, *counted)] = await connection.fetch(
                COUNT_USAGE,
                caller.team,
                limits.requests_per_minute,
                caller.key_id,
                reservation,
                *release_row,
            )
        if not has_key:
            raise KeyRevokedError
        usage = Usage(*counted)._replace(chats_now=chats_now)
        return Standing(Release(*release_row), limits, usage)

    async def keep_place(self, reservation: UUID) -> Release:
        async with self.connection() as connection:
            [row] = await connection.fetch(
                KEEP_PLACE_AND_FIND_RELEASE,
                reservation,
                LOST_AFTER,
            )
        return Release(*row)

    async def reserve(
        self,
        reservation: UUID,
        caller: Caller,
        choice: Choice,
        tokens: Tokens,
    ) -> bool:
        async with self.connection() as connection:
            try:
                async with connection.transaction():
                    try:
                        return await decide(
                            connection,
                            reservation,
                            caller,
                            choice,
                            tokens,
                        )
                    except PlatformFullError as error:
                        await connection.execute(TURN_AWAY, caller.key_id, TOLD_TO_WAIT)
                        refusal = error
                raise refusal
            except (KeyRevokedError, OverWholeQuotaError, QuotaReachedError):
                await connection.execute(LEAVE_QUEUE, reservation)
                raise

    async def settle(self, reservation: UUID, settlement: Settlement) -> bool:
        prompt, answer = settlement.usage or (None, None)
        async with self.connection() as connection:
            return await connection.fetchval(
                SETTLE,
                reservation,
                settlement.outcome,
                prompt,
                answer,
                settlement.seconds_to_first_byte,
                settlement.seconds_total,
            )

    async def count_chats(self) -> PlatformChats:
        async with self.connection() as connection:
            [row] = await connection.fetch(COUNT_CHATS, LOST_AFTER, KEEPS_TURN_FOR)
        return PlatformChats(*row)

    async def find_old_slots(self) -> list[UUID]:
        async with self.connection() as connection:
            return [
                each for (each,) in await connection.fetch(FIND_OLD_SLOTS, ASK_AFTER)
            ]

    async def free_slot(self, reservation: UUID) -> None:
        async with self.connection() as connection:
            await connection.execute(FREE_SLOT, reservation)

    async def clean_up(self) -> None:
        async with self.connection() as connection, connection.transaction():
            if await connection.fetchval(BE_THE_ONLY_CLEANER):
                await connection.execute(ABANDON, ABANDONED_AFTER)
                await connection.execute(DELETE_OLD, KEPT_FOR)
