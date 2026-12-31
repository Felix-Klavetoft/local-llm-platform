import asyncio
import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Literal, NamedTuple

import asyncpg

from local_llm_platform.controller.limits import TALLIES, Stop, Tallies
from local_llm_platform.controller.measurements import Moment
from local_llm_platform.controller.requests import ReleaseRequest

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

    from asyncpg import Connection

    from local_llm_platform.controller.requests import Requests

DATABASE_SECONDS = 5
LOCK_POLL_SECONDS = 0.5
FIRST_OWNER = 1
NOTICE_A_LOST_CONTROLLER = {
    "tcp_keepalives_idle": "10",
    "tcp_keepalives_interval": "5",
    "tcp_keepalives_count": "3",
}

type Phase = Literal["steady", "starting", "testing", "shifting"]

TAKE_TURN = "SELECT pg_try_advisory_lock(hashtext('local_llm_platform releases'))"

TAKE_OVER = "UPDATE release SET written_by = owner + 1 RETURNING owner"

SKIP = """
INSERT INTO release_requests (number, request, ended_at, result, detail)
VALUES ($1, $2, now(), 'skipped', 'it was in git before the platform was')
"""

READ = """
SELECT
    phase, candidate_share, active_version, candidate_version,
    number, request, baseline, step,
    extract(epoch FROM step_started_at)::double precision,
    extract(epoch FROM now() - step_started_at)::double precision,
    extract(epoch FROM trouble_since)::double precision,
    extract(epoch FROM now() - trouble_since)::double precision
FROM release LEFT JOIN release_requests ON result IS NULL
"""

FIND_TAKEN = "SELECT number FROM release_requests"

FIND_REQUESTS = "SELECT number, request FROM release_requests"

TAKE = "INSERT INTO release_requests (number, request) VALUES ($1, $2)"

KEEP_OWNER = "UPDATE release SET written_by = $1"

CHANGE_RELEASE = """
UPDATE release SET
    written_by = $1, phase = $2, candidate_share = $3, candidate_version = $4
"""

START_STEP = """
UPDATE release_requests SET
    step = $1,
    step_started_at = now(),
    trouble_since = NULL,
    baseline = coalesce($2, baseline),
    right_answers = coalesce($3, right_answers)
WHERE result IS NULL
"""

START_TROUBLE = "UPDATE release_requests SET trouble_since = now() WHERE result IS NULL"

END_TROUBLE = "UPDATE release_requests SET trouble_since = NULL WHERE result IS NULL"

SWITCH = """
UPDATE release SET
    written_by = $1, phase = 'steady', candidate_share = 0, candidate_version = NULL,
    active_version = candidate_version, previous_version = active_version
"""

END = """
UPDATE release_requests SET
    ended_at = now(), result = $1, reason = $2, detail = $3,
    right_answers = coalesce($4, right_answers)
WHERE result IS NULL
"""

SHOW_SHARE = "SELECT active_version, candidate_version, candidate_share FROM release"

FIND_LAST_ENDED = """
SELECT request ->> 'version', reason FROM release_requests
WHERE result IN ('released', 'stopped') ORDER BY ended_at DESC LIMIT 1
"""

FIND_RIGHT_ANSWERS = """
SELECT DISTINCT ON (request ->> 'version')
    request ->> 'version' AS version, right_answers
FROM release_requests WHERE right_answers IS NOT NULL
ORDER BY request ->> 'version', taken_at DESC
"""


class Stage(NamedTuple):
    phase: Phase
    share: int = 0


STAGES = (
    Stage("steady"),
    Stage("starting"),
    Stage("testing"),
    Stage("shifting", 10),
    Stage("shifting", 50),
    Stage("shifting", 100),
)
LAST_STAGE = STAGES[-1]


class Progress(NamedTuple):
    number: int
    request: ReleaseRequest
    stage: Stage
    active: str
    running: str | None
    baseline: Tallies | None
    start: Moment
    trouble: Moment | None = None
    is_changed_by_hand: bool = False

    @property
    def candidate(self) -> str:
        return self.request.version

    @property
    def longest_seconds(self) -> int | None:
        match self.stage.phase:
            case "starting":
                return self.request.start_seconds
            case "testing":
                return None
            case "steady" | "shifting":
                return self.request.longest_step_seconds


class Shown(NamedTuple):
    shares: dict[str, int]
    stopped: tuple[str, str] | None
    right_answers: dict[str, int]


class ReleaseBook:
    def __init__(self, connection: Connection, owner: int) -> None:
        self._connection = connection
        self._lock = asyncio.Lock()
        self.owner = owner

    async def read(self) -> Progress | None:
        async with self._turn():
            [row] = await self._connection.fetch(READ)
        phase, share, active, running, number, request, baseline, *others = row
        if number is None:
            return None
        wanted = ReleaseRequest.model_validate_json(request)
        step: int
        step, started_at, start_ago, trouble_at, trouble_ago = others
        stage = STAGES[step]
        return Progress(
            number,
            wanted,
            stage,
            active,
            running,
            TALLIES.validate_json(baseline) if baseline else None,
            Moment(started_at, start_ago),
            None if trouble_at is None else Moment(trouble_at, trouble_ago),
            (Stage(phase, share), running)
            != (stage, None if stage == STAGES[0] else wanted.version),
        )

    async def find_replaced(self, requests: Requests) -> set[int]:
        async with self._turn():
            taken = await self._connection.fetch(FIND_REQUESTS)
        return {
            number
            for number, request in taken
            if number in requests
            and json.loads(request) != requests[number].model_dump()
        }

    async def take_next(self, requests: Requests) -> int | None:
        async with self._turn():
            taken = {number for (number,) in await self._connection.fetch(FIND_TAKEN)}
            waiting = requests.keys() - taken
            if not waiting or await self._phase() != "steady":
                return None
        number = min(waiting)
        async with self._transaction():
            await self._connection.execute(KEEP_OWNER, self.owner)
            await self._connection.execute(
                TAKE,
                number,
                requests[number].model_dump_json(),
            )
        return number

    async def start_step(
        self,
        stage: Stage,
        candidate: str,
        baseline: Tallies | None = None,
        right_answers: int | None = None,
    ) -> None:
        async with self._transaction():
            await self._connection.execute(
                CHANGE_RELEASE,
                self.owner,
                stage.phase,
                stage.share,
                candidate,
            )
            await self._connection.execute(
                START_STEP,
                STAGES.index(stage),
                TALLIES.dump_json(baseline).decode() if baseline else None,
                right_answers,
            )

    async def note_trouble(self, *, is_there: bool) -> None:
        async with self._transaction():
            await self._connection.execute(KEEP_OWNER, self.owner)
            await self._connection.execute(START_TROUBLE if is_there else END_TROUBLE)

    async def finish(self) -> None:
        async with self._transaction():
            await self._connection.execute(SWITCH, self.owner)
            await self._connection.execute(END, "released", None, None, None)

    async def stop(self, stop: Stop) -> None:
        async with self._transaction():
            await self._connection.execute(
                CHANGE_RELEASE,
                self.owner,
                "steady",
                0,
                None,
            )
            await self._connection.execute(
                END,
                "stopped",
                stop.reason,
                stop.detail,
                stop.right_answers,
            )

    async def show(self) -> Shown:
        async with self._turn():
            [(active, candidate, share)] = await self._connection.fetch(SHOW_SHARE)
            last = await self._connection.fetchrow(FIND_LAST_ENDED)
            tested = await self._connection.fetch(FIND_RIGHT_ANSWERS)
        return Shown(
            {active: 100 - share} | ({candidate: share} if candidate else {}),
            (last[0], last[1]) if last and last[1] else None,
            {row["version"]: row["right_answers"] for row in tested},
        )

    async def _phase(self) -> str:
        return await self._connection.fetchval("SELECT phase FROM release")

    @asynccontextmanager
    async def _turn(self) -> AsyncGenerator[None]:
        async with self._lock, _in_time(self._connection):
            yield

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[None]:
        async with self._turn(), self._connection.transaction():
            yield


@asynccontextmanager
async def _in_time(connection: Connection) -> AsyncGenerator[None]:
    clock = asyncio.get_running_loop()
    too_late = clock.call_later(DATABASE_SECONDS, connection.terminate)
    try:
        yield
    finally:
        too_late.cancel()


async def _wait_for_turn(connection: Connection) -> None:
    while True:
        async with _in_time(connection):
            if await connection.fetchval(TAKE_TURN):
                return
        await asyncio.sleep(LOCK_POLL_SECONDS)


@asynccontextmanager
async def own_releases(url: str, in_git: Requests) -> AsyncGenerator[ReleaseBook]:
    connection = await asyncpg.connect(
        url,
        timeout=DATABASE_SECONDS,
        server_settings=NOTICE_A_LOST_CONTROLLER,
    )
    try:
        await _wait_for_turn(connection)
        async with _in_time(connection), connection.transaction():
            owner: int = await connection.fetchval(TAKE_OVER)
            if owner == FIRST_OWNER:
                await connection.executemany(SKIP, _as_rows(in_git))
        yield ReleaseBook(connection, owner)
    finally:
        connection.terminate()


def _as_rows(requests: Requests) -> Iterable[tuple[int, str]]:
    return [
        (number, request.model_dump_json()) for number, request in requests.items()
    ]
