from typing import TYPE_CHECKING, Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    TypeAdapter,
)

from local_llm_platform.gateway.metrics import SECONDS
lazy from local_llm_platform.releases.versions import VersionName

if TYPE_CHECKING:
    from pathlib import Path

QUESTIONS = (
    "What is a relay race?",
    "Name three things that keep food cold.",
    "How does a bicycle stay upright?",
    "Write two sentences about rain.",
    "What does a librarian do?",
    "Why is the sky blue?",
    "Explain what a budget is.",
    "How do you boil an egg?",
    "What is the difference between a lake and a river?",
    "Give a short tip for packing a suitcase.",
)

Percent = Annotated[int, Field(ge=0, le=100)]


def _measured(seconds: float) -> float:
    if seconds not in SECONDS:
        message = f"the gateway measures only at {SECONDS} seconds"
        raise ValueError(message)
    return seconds


class Written(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Limit(Written):
    most_percent: Percent
    most_above_others_percent: Percent


class SlowLimit(Limit):
    after_seconds: Annotated[float, AfterValidator(_measured)]


class ReleaseRequest(Written):
    version: VersionName
    failed: Limit
    first_text: SlowLimit
    total: SlowLimit
    chats_per_step: Annotated[int, Field(ge=100)]
    step_seconds: PositiveInt
    last_step_seconds: PositiveInt
    longest_step_seconds: PositiveInt
    start_seconds: PositiveInt
    missing_seconds: PositiveInt


def _steps_can_end(request: ReleaseRequest) -> ReleaseRequest:
    questions = len(QUESTIONS) * request.total.after_seconds
    if (
        request.longest_step_seconds <= request.step_seconds
        or request.longest_step_seconds < request.last_step_seconds + questions
    ):
        message = "longest_step_seconds is too short for the steps"
        raise ValueError(message)
    return request


type NewRequest = Annotated[ReleaseRequest, AfterValidator(_steps_can_end)]
type Requests = dict[PositiveInt, NewRequest]

REQUESTS = TypeAdapter[Requests](Requests)


def read_requests(path: Path) -> Requests:
    return REQUESTS.validate_json(path.read_bytes())
