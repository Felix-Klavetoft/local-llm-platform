from datetime import timedelta
from typing import Literal, NamedTuple

LONGEST_REQUEST = timedelta(minutes=30)
ABANDONED_AFTER = 2 * LONGEST_REQUEST
KEPT_FOR = timedelta(days=30)
LOST_AFTER = timedelta(seconds=5)
ASK_AFTER = timedelta(seconds=10)
BUSY_SECONDS = 5
TOLD_TO_WAIT = timedelta(seconds=BUSY_SECONDS)
KEEPS_TURN_FOR = 2 * TOLD_TO_WAIT

type Outcome = Literal["complete", "failed", "timed_out", "hung_up"]


class Caller(NamedTuple):
    key_id: str
    team: str


class Tokens(NamedTuple):
    prompt: int
    answer: int


class Settlement(NamedTuple):
    outcome: Outcome
    usage: Tokens | None
    seconds_to_first_byte: float | None
    seconds_total: float


class Limits(NamedTuple):
    requests_per_minute: int
    tokens_per_day: int
    concurrent_requests: int


class Usage(NamedTuple):
    seconds_to_next_request: int | None
    tokens_today: int
    seconds_to_midnight: int
    chats_now: int


class PlatformLimits(NamedTuple):
    concurrent_requests: int
    waiting_requests: int


class PlatformLoad(NamedTuple):
    running: int
    waiting_before: int
    is_in_queue: bool
    is_place_kept: bool


class PlatformChats(NamedTuple):
    running: int
    waiting: int
    waiting_limit: int


class QuotaReachedError(Exception):
    def __init__(self, limit: str, message: str, wait_seconds: int) -> None:
        super().__init__(f"{message}, try again in {wait_seconds} seconds")
        self.limit = limit
        self.wait_seconds = wait_seconds


class OverWholeQuotaError(Exception):
    pass


class PlatformFullError(Exception):
    def __init__(self) -> None:
        super().__init__(
            "the platform runs as many chats as it can and its queue is full, "
            f"try again in {BUSY_SECONDS} seconds",
        )


class KeyRevokedError(Exception):
    pass


class ReleaseChangedError(Exception):
    pass


def check_quota(limits: Limits, usage: Usage, tokens: Tokens) -> None:
    needed = sum(tokens)
    if needed > limits.tokens_per_day:
        message = (
            f"the messages and the longest answer need {needed} tokens, and the team "
            f"may use {limits.tokens_per_day} in a whole day"
        )
        raise OverWholeQuotaError(message)
    reached: list[QuotaReachedError] = []
    if usage.seconds_to_next_request is not None:
        message = f"the team may start {limits.requests_per_minute} requests per minute"
        reached.append(
            QuotaReachedError(
                "requests_per_minute",
                message,
                usage.seconds_to_next_request,
            ),
        )
    if usage.tokens_today + needed > limits.tokens_per_day:
        message = (
            f"the team may use {limits.tokens_per_day} tokens per UTC day, "
            f"{usage.tokens_today} are used or reserved and the request needs {needed}"
        )
        reached.append(
            QuotaReachedError("tokens_per_day", message, usage.seconds_to_midnight),
        )
    if usage.chats_now >= limits.concurrent_requests:
        message = (
            f"the team may have {limits.concurrent_requests} chats at once, "
            "running or in the queue"
        )
        reached.append(QuotaReachedError("concurrent_requests", message, BUSY_SECONDS))
    if reached:
        raise max(reached, key=lambda refusal: refusal.wait_seconds)


def gets_slot(limits: PlatformLimits, load: PlatformLoad) -> bool:
    free_slots = max(limits.concurrent_requests - load.running, 0)
    if load.waiting_before < free_slots:
        return True
    places = free_slots + limits.waiting_requests - load.is_place_kept
    if load.is_in_queue or load.waiting_before < places:
        return False
    raise PlatformFullError
