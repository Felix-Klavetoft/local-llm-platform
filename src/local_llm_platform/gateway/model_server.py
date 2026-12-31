import json
import re
from codecs import BOM_UTF8
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Literal, NamedTuple
lazy from uuid import UUID

import httpx2
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from local_llm_platform.gateway.errors import ErrorCode, GatewayError
from local_llm_platform.keys.quotas import Tokens

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

CONNECT_SECONDS = 5
HEALTH_SECONDS = 5
ASK_SECONDS = 5
EVENT_END = b"\n\n"
LAST_DATA = b"[DONE]"
LINE_END = re.compile(rb"\r\n|\r|\n")

type Tokenized = Annotated[int, Field(strict=True, ge=0, lt=2**31)]
type EndedWell = Literal["stop", "length"]
type OnlyIndex = Literal[0]


class TokenCount(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    count: Tokenized


class Generation(BaseModel):
    state: Literal["running", "ended", "unknown"]


class ReportedUsage(BaseModel):
    prompt_tokens: Tokenized
    completion_tokens: Tokenized


class Message(BaseModel):
    content: str


class WholeChoice(BaseModel):
    index: OnlyIndex = 0
    message: Message
    finish_reason: EndedWell


class WholeChat(BaseModel):
    choices: tuple[WholeChoice]
    error: None = None


class WithUsage(BaseModel):
    usage: object = None


class Delta(BaseModel):
    content: str | None = None


class Choice(BaseModel):
    index: OnlyIndex = 0
    delta: Delta
    finish_reason: EndedWell | None = None


class Chunk(BaseModel):
    choices: Annotated[list[Choice], Field(max_length=1)] = []
    usage: object = None
    error: object = None

    @property
    def is_readable(self) -> bool:
        return self.error is not None or "choices" in self.model_fields_set

    @property
    def is_usage_report(self) -> bool:
        return not self.choices and self.usage is not None

    @property
    def has_text(self) -> bool:
        return any(choice.delta.content for choice in self.choices)

    @property
    def lets_the_stream_end(self) -> bool:
        return self.error is not None or any(
            choice.finish_reason for choice in self.choices
        )


class Event(NamedTuple):
    content: bytes
    data: bytes


class WholeAnswer(NamedTuple):
    content: bytes
    usage: Tokens | None
    is_whole: bool


class ChatEvent(NamedTuple):
    content: bytes
    chunk: Chunk
    is_last: bool


def read_as[T: BaseModel](shape: type[T], data: bytes) -> T | None:
    try:
        return shape.model_validate_json(data)
    except ValidationError:
        return None


def model_error() -> GatewayError:
    return GatewayError(
        ErrorCode.MODEL_UNAVAILABLE,
        "the model server did not give a complete answer",
    )


def refusal(status: int) -> GatewayError:
    if status == HTTPStatus.BAD_REQUEST:
        return GatewayError(
            ErrorCode.REFUSED_BY_MODEL,
            "the model server refused the request",
        )
    if status == HTTPStatus.GATEWAY_TIMEOUT:
        return too_slow()
    return model_error()


def too_slow() -> GatewayError:
    return GatewayError(
        ErrorCode.MODEL_TIMEOUT,
        "the answer took too long",
    )


class ModelServer:
    def __init__(self, url: str, key: str) -> None:
        self.client = httpx2.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {key}"},
            limits=httpx2.Limits(max_connections=None, max_keepalive_connections=0),
            timeout=httpx2.Timeout(None, connect=CONNECT_SECONDS),
            trust_env=False,
        )

    async def is_healthy(self, version: str) -> bool:
        try:
            answer = await self.client.get(
                f"/versions/{version}/health",
                timeout=HEALTH_SECONDS,
            )
        except httpx2.HTTPError:
            return False
        return answer.status_code == HTTPStatus.OK

    async def has_ended(self, generation: UUID) -> bool:
        try:
            answer = await self.client.get(
                f"/generations/{generation}",
                timeout=ASK_SECONDS,
            )
            state = Generation.model_validate_json(answer.content).state
        except httpx2.HTTPError, ValidationError:
            return False
        return answer.status_code == HTTPStatus.OK and state != "running"

    async def count_tokens(self, version: str, prompt: Mapping[str, object]) -> int:
        async with self.post(version, "/tokenize", prompt) as answer:
            try:
                return TokenCount.model_validate_json(await answer.aread()).count
            except ValidationError:
                raise model_error() from None

    @asynccontextmanager
    async def post(
        self,
        version: str,
        path: str,
        body: Mapping[str, object],
        headers: Mapping[str, str] | None = None,
    ) -> AsyncGenerator[httpx2.Response]:
        try:
            async with self.client.stream(
                "POST",
                f"/versions/{version}{path}",
                json=body,
                headers=headers,
            ) as answer:
                if answer.status_code != HTTPStatus.OK:
                    raise refusal(answer.status_code)
                yield answer
        except httpx2.HTTPError:
            raise model_error() from None


def as_event(body: Mapping[str, object]) -> bytes:
    return b"data: " + json.dumps(body).encode() + EVENT_END


def read_usage(usage: object, reserved: Tokens) -> Tokens | None:
    try:
        reported = ReportedUsage.model_validate(usage)
    except ValidationError:
        return None
    tokens = Tokens(reported.prompt_tokens, reported.completion_tokens)
    is_possible = tokens.prompt <= reserved.prompt and tokens.answer <= reserved.answer
    return tokens if is_possible else None


async def whole_answer(answer: httpx2.Response, reserved: Tokens) -> WholeAnswer:
    content = await answer.aread()
    reported = read_as(WithUsage, content)
    return WholeAnswer(
        content,
        read_usage(reported.usage, reserved) if reported else None,
        read_as(WholeChat, content) is not None,
    )


async def whole_lines(answer: httpx2.Response) -> AsyncGenerator[bytes]:
    rest = b""
    ended_with_cr = False
    async for piece in answer.aiter_bytes():
        new = piece.removeprefix(b"\n") if ended_with_cr else piece
        ended_with_cr = piece.endswith(b"\r")
        *lines, rest = LINE_END.split(rest + new)
        for line in lines:
            yield line


async def whole_events(answer: httpx2.Response) -> AsyncGenerator[Event]:
    event = b""
    data: list[bytes] = []
    mark = BOM_UTF8
    async for line in whole_lines(answer):
        event += line + b"\n"
        field = line.removeprefix(mark)
        mark = b""
        name, _, value = field.partition(b":")
        if name == b"data":
            data.append(value.removeprefix(b" "))
        if not field:
            yield Event(event, b"\n".join(data))
            if data == [LAST_DATA]:
                return
            event = b""
            data = []
    raise model_error()


async def whole_chat(answer: httpx2.Response) -> AsyncGenerator[ChatEvent]:
    can_end = False
    async for event in whole_events(answer):
        is_last = event.data == LAST_DATA
        chunk = read_as(Chunk, event.data) or Chunk()
        can_end = can_end or chunk.lets_the_stream_end
        is_ignored = not event.data
        if not (can_end if is_last else is_ignored or chunk.is_readable):
            raise model_error()
        yield ChatEvent(event.content, chunk, is_last)
