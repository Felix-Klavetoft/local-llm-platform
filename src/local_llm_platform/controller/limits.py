from enum import StrEnum
from typing import TYPE_CHECKING, NamedTuple

from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from local_llm_platform.controller.requests import Limit, ReleaseRequest


class Reason(StrEnum):
    REQUEST_NOT_POSSIBLE = "request_not_possible"
    CHANGED_BY_HAND = "changed_by_hand"
    NOT_READY = "not_ready"
    WRONG_ANSWERS = "wrong_answers"
    FAILED = "failed"
    SLOW_FIRST_TEXT = "slow_first_text"
    SLOW_TOTAL = "slow_total"
    TOO_FEW_CHATS = "too_few_chats"
    MEASUREMENTS_MISSING = "measurements_missing"


class Stop(NamedTuple):
    reason: Reason
    detail: str
    right_answers: int | None = None


class Tally(NamedTuple):
    bad: int
    chats: int

    def __str__(self) -> str:
        return f"{self.bad} of {self.chats}"


class Tallies(NamedTuple):
    failed: Tally
    first_text: Tally
    total: Tally

    @property
    def fewest_chats(self) -> int:
        return min(tally.chats for tally in self)


TALLIES = TypeAdapter(Tallies)


class Rule(NamedTuple):
    reason: Reason
    limit: Limit
    words: str


def rules(request: ReleaseRequest) -> Iterable[Rule]:
    first_text, total = request.first_text, request.total
    return (
        Rule(Reason.FAILED, request.failed, "chats failed"),
        Rule(
            Reason.SLOW_FIRST_TEXT,
            first_text,
            f"answers took over {first_text.after_seconds} seconds to show text",
        ),
        Rule(
            Reason.SLOW_TOTAL,
            total,
            f"answers took over {total.after_seconds} seconds in total",
        ),
    )


def find_broken(request: ReleaseRequest, candidate: Tallies) -> Stop | None:
    for rule, tally in zip(rules(request), candidate, strict=True):
        chats = max(tally.chats, request.chats_per_step)
        if tally.bad * 100 > rule.limit.most_percent * chats:
            return Stop(
                rule.reason,
                f"{tally} {rule.words}, and the limit is {rule.limit.most_percent}%",
            )
    return None


def find_worse(
    request: ReleaseRequest,
    candidate: Tallies,
    others: Mapping[str, Tallies],
) -> Stop | None:
    for name, tallies in others.items():
        for rule, tally, other in zip(rules(request), candidate, tallies, strict=True):
            margin = rule.limit.most_above_others_percent
            allowed = (other.bad * 100 + margin * other.chats) * tally.chats
            if tally.bad * 100 * other.chats > allowed:
                return Stop(
                    rule.reason,
                    f"{tally} {rule.words}, and {other} for {name}. "
                    f"The limit is {margin} percentage points more",
                )
    return None
