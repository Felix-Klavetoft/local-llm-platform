from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PositiveInt,
    ValidationError,
    model_validator,
)

from local_llm_platform.gateway.errors import ErrorCode, GatewayError

StopText = Annotated[str, Field(min_length=1)]


def as_list(stop: object) -> object:
    return [stop] if isinstance(stop, str) else stop


StopTexts = Annotated[list[StopText], Field(max_length=4), BeforeValidator(as_list)]


class RequestPart(BaseModel):
    model_config = ConfigDict(
        allow_inf_nan=False,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        strict=True,
    )


class Message(RequestPart):
    role: Literal["system", "user", "assistant"]
    content: str


class StreamOptions(RequestPart):
    include_usage: bool | None = None


class ChatRequest(RequestPart):
    model: str
    messages: Annotated[list[Message], Field(min_length=1)]
    max_completion_tokens: PositiveInt | None = None
    max_tokens: PositiveInt | None = None
    n: Annotated[int, Field(ge=1, le=1)] | None = None
    stream: bool | None = None
    stream_options: StreamOptions | None = None
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(gt=0, le=1)] | None = None
    frequency_penalty: Annotated[float, Field(ge=-2, le=2)] | None = None
    presence_penalty: Annotated[float, Field(ge=-2, le=2)] | None = None
    seed: Annotated[int, Field(ge=-(2**63), lt=2**63)] | None = None
    stop: StopTexts | None = None

    @model_validator(mode="after")
    def settings_fit_together(self) -> Self:
        if self.max_tokens is not None and self.max_completion_tokens is not None:
            message = "send max_completion_tokens or max_tokens, not both"
            raise ValueError(message)
        if self.stream_options is not None and not self.stream:
            message = "stream_options needs stream to be true"
            raise ValueError(message)
        return self

    @property
    def asked_tokens(self) -> int | None:
        return self.max_completion_tokens or self.max_tokens

    @property
    def wants_usage(self) -> bool:
        return bool(self.stream_options and self.stream_options.include_usage)

    def prompt(self) -> dict[str, object]:
        return self.model_dump(include={"model", "messages"})

    def for_model(self, answer_tokens: int) -> dict[str, object]:
        settings = self.model_dump(
            exclude={"max_tokens", "max_completion_tokens", "stream_options"},
            exclude_none=True,
        )
        if self.stream:
            settings["stream_options"] = {"include_usage": True}
        return {**settings, "max_completion_tokens": answer_tokens}


def parse_chat(body: bytes) -> ChatRequest:
    try:
        return ChatRequest.model_validate_json(body)
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False)[0]
        param = ".".join(str(part) for part in first["loc"]) or None
        message = f"{param}: {first['msg']}" if param else first["msg"]
        raise GatewayError(
            ErrorCode.INVALID_REQUEST,
            message,
            param,
        ) from None


def check_answer_limit(chat: ChatRequest, max_answer_tokens: int) -> None:
    if chat.asked_tokens is not None and chat.asked_tokens > max_answer_tokens:
        raise GatewayError(
            ErrorCode.ANSWER_TOO_LONG,
            f"an answer can have at most {max_answer_tokens} tokens, "
            f"the request asks for {chat.asked_tokens}",
        )


def fit_answer(
    chat: ChatRequest,
    prompt_tokens: int,
    max_answer_tokens: int,
    max_context_tokens: int,
) -> int:
    room = max_context_tokens - prompt_tokens
    if room < (chat.asked_tokens or 1):
        raise GatewayError(
            ErrorCode.CONTEXT_LENGTH_EXCEEDED,
            f"the messages and the answer can have at most {max_context_tokens} "
            f"tokens together, the messages have {prompt_tokens} and the answer "
            f"needs {chat.asked_tokens or 1}",
            "messages",
        )
    return chat.asked_tokens or min(max_answer_tokens, room)
