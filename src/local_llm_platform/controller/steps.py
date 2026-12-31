import logging
from typing import TYPE_CHECKING, NamedTuple

from local_llm_platform.controller.book import LAST_STAGE, STAGES
from local_llm_platform.controller.limits import (
    Reason,
    Stop,
    Tallies,
    find_broken,
    find_worse,
)

if TYPE_CHECKING:
    from local_llm_platform.controller.book import Progress, ReleaseBook
    from local_llm_platform.controller.measurements import Prometheus
    from local_llm_platform.controller.model import Model
    from local_llm_platform.controller.requests import Requests
    from local_llm_platform.releases.versions import PinnedVersions

logger = logging.getLogger("release controller")


class Passed(NamedTuple):
    baseline: Tallies | None = None
    right_answers: int | None = None


class Waits(NamedTuple):
    reason: Reason
    detail: str


type Decision = Passed | Stop | Waits


class Controller:
    def __init__(
        self,
        book: ReleaseBook,
        model: Model,
        prometheus: Prometheus,
        requests: Requests,
        pinned: PinnedVersions,
    ) -> None:
        self._book = book
        self._model = model
        self._prometheus = prometheus
        self._requests = requests
        self._pinned = pinned

    async def advance(self) -> None:
        now = await self._book.read()
        if now is None:
            number = await self._book.take_next(self._requests)
            if number is not None:
                logger.info("request %d: %s", number, self._requests[number].version)
            return
        decision = end_in_time(now, await self._check(now))
        if isinstance(decision, Waits):
            return
        if isinstance(decision, Stop):
            await self._book.stop(decision)
            logger.warning(
                "request %d: %s is stopped, %s gets all chats: %s, %s",
                now.number,
                now.candidate,
                now.active,
                decision.reason,
                decision.detail,
            )
        elif now.stage == LAST_STAGE:
            await self._book.finish()
            logger.info("request %d: %s is released", now.number, now.candidate)
        else:
            stage = STAGES[STAGES.index(now.stage) + 1]
            await self._book.start_step(stage, now.candidate, *decision)
            logger.info(
                "request %d: %s is %s, with %d%% of the chats",
                now.number,
                now.candidate,
                stage.phase,
                stage.share,
            )

    async def _check(self, now: Progress) -> Decision:
        if now.is_changed_by_hand:
            detail = "somebody else changed the row in the table release"
            return Stop(Reason.CHANGED_BY_HAND, detail)
        match now.stage.phase:
            case "steady":
                return await self._measure_baseline(now)
            case "starting":
                return await self._warm_up(now)
            case "testing":
                return await self._test(now)
            case "shifting":
                return await self._watch(now)

    async def _measure_baseline(self, now: Progress) -> Decision:
        if now.candidate == now.active:
            detail = "the version is active already"
            return Stop(Reason.REQUEST_NOT_POSSIBLE, detail)
        if now.candidate not in self._pinned.versions:
            detail = "versions.json does not pin the version"
            return Stop(Reason.REQUEST_NOT_POSSIBLE, detail)
        read = await self._prometheus.read([now.active], now.start, now.request)
        measured = await self._enough(now, read)
        if not isinstance(measured, dict):
            return measured
        return Passed(baseline=measured[now.active])

    async def _warm_up(self, now: Progress) -> Decision:
        for version in (now.candidate, now.active):
            if not (
                await self._model.server.is_healthy(version)
                and await self._model.answers(version)
            ):
                return Waits(Reason.NOT_READY, f"{version} did not answer")
        return Passed()

    async def _test(self, now: Progress) -> Decision:
        verdict = await self._model.test_quality(now.candidate)
        right = None
        if verdict.has_ended:
            right = sum(answer.grade == "right" for answer in verdict.answers)
        if verdict.result == "refused":
            return Stop(Reason.WRONG_ANSWERS, "; ".join(verdict.reasons), right)
        return Passed(right_answers=right)

    async def _watch(self, now: Progress) -> Decision:
        measured = await self._measure(now)
        if not isinstance(measured, dict):
            return measured
        active = measured.get(now.active)
        if active is None:
            active = await self._model.ask_all(now.active, now.request)
            if active is None:
                detail = f"{now.active} did not answer the questions for comparison"
                return Waits(Reason.MEASUREMENTS_MISSING, detail)
            measured = await self._measure(now._replace(trouble=None))
            if not isinstance(measured, dict):
                return measured
        others = {now.active: active}
        if now.baseline:
            others[f"{now.active} before the release"] = now.baseline
        return find_worse(now.request, measured[now.candidate], others) or Passed()

    async def _measure(self, now: Progress) -> dict[str, Tallies] | Stop | Waits:
        versions = [now.candidate]
        if now.stage != LAST_STAGE:
            versions.append(now.active)
        read = await self._prometheus.read(versions, now.start, now.request)
        broken = find_broken(now.request, read[now.candidate]) if read else None
        if broken:
            return broken
        if not await self._model.server.is_healthy(now.candidate):
            detail = f"{now.candidate} was down"
            return await self._in_trouble(now, Reason.NOT_READY, detail)
        return await self._enough(now, read)

    async def _enough(
        self,
        now: Progress,
        measured: dict[str, Tallies] | None,
    ) -> dict[str, Tallies] | Stop | Waits:
        if measured is None:
            detail = "Prometheus had no measurements"
            return await self._in_trouble(now, Reason.MEASUREMENTS_MISSING, detail)
        if now.trouble:
            await self._book.note_trouble(is_there=False)
        return wait_for_chats(now, measured) or measured

    async def _in_trouble(
        self,
        now: Progress,
        reason: Reason,
        detail: str,
    ) -> Stop | Waits:
        longest = now.request.missing_seconds
        if now.trouble is None:
            await self._book.note_trouble(is_there=True)
        elif now.trouble.seconds_ago > longest:
            return Stop(reason, over(detail, longest))
        return Waits(reason, detail)


def wait_for_chats(now: Progress, measured: dict[str, Tallies]) -> Waits | None:
    request = now.request
    is_last = now.stage == LAST_STAGE
    least = request.last_step_seconds if is_last else request.step_seconds
    if now.start.seconds_ago >= least and all(
        tallies.fewest_chats >= request.chats_per_step for tallies in measured.values()
    ):
        return None
    counts = " and ".join(
        f"{tallies.fewest_chats} for {version}" for version, tallies in measured.items()
    )
    return Waits(
        Reason.TOO_FEW_CHATS,
        f"each version needs {request.chats_per_step} complete streamed chats, "
        f"and there were {counts}",
    )


def end_in_time(now: Progress, decision: Decision) -> Decision:
    longest = now.longest_seconds
    if (
        isinstance(decision, Stop)
        or longest is None
        or now.start.seconds_ago <= longest
    ):
        return decision
    if isinstance(decision, Waits):
        return Stop(decision.reason, over(decision.detail, longest))
    if now.stage == LAST_STAGE:
        detail = f"{now.active} answered the questions for comparison too late"
        return Stop(Reason.MEASUREMENTS_MISSING, over(detail, longest))
    is_starting = now.stage.phase == "starting"
    reason = Reason.NOT_READY if is_starting else Reason.TOO_FEW_CHATS
    return Stop(reason, over("the step was done too late", longest))


def over(detail: str, seconds: int) -> str:
    return f"{detail}, and the limit is {seconds} seconds"
