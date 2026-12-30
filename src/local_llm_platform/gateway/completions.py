import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from http import HTTPStatus
from secrets import randbelow
from typing import TYPE_CHECKING, Protocol
from uuid import UUID, uuid4
lazy from collections.abc import Coroutine

from starlette.requests import ClientDisconnect, Request

from local_llm_platform.gateway.chat import (
    ChatRequest,
    check_answer_limit,
    fit_answer,
    parse_chat,
)
from local_llm_platform.gateway.errors import ErrorCode, GatewayError, invalid_key
from local_llm_platform.gateway.metrics import RESULTS, Metrics
from local_llm_platform.gateway.model_server import (
    LAST_DATA,
    ModelServer,
    as_event,
    has_text,
    read_chunk,
    read_usage,
    too_slow,
    whole_answer,
    whole_events,
)
from local_llm_platform.keys.quotas import (
    BUSY_SECONDS,
    Caller,
    KeyRevokedError,
    Outcome,
    OverWholeQuotaError,
    PlatformFullError,
    QuotaReachedError,
    ReleaseChangedError,
    Settlement,
    Tokens,
)
from local_llm_platform.keys.store import DatabaseDownError
from local_llm_platform.releases.state import Choice
lazy from local_llm_platform.gateway.settings import Settings
lazy from local_llm_platform.gateway.slots import Slots
lazy from local_llm_platform.releases.state import Release

if TYPE_CHECKING:
    import httpx2
    from starlette.types import Receive, Scope, Send

EVENT_STREAM = b"text/event-stream; charset=utf-8"
JSON = b"application/json"
QUEUE_POLL_SECONDS = 0.25
KEEP_SECONDS = 1

type Refusal = (
    DatabaseDownError
    | KeyRevokedError
    | OverWholeQuotaError
    | PlatformFullError
    | QuotaReachedError
)

logger = logging.getLogger("gateway")


class Quotas(Protocol):
    async def find_release(self) -> Release: ...

    async def keep_place(self, reservation: UUID) -> Release: ...

    async def reserve(
        self,
        reservation: UUID,
        caller: Caller,
        choice: Choice,
        tokens: Tokens,
    ) -> bool: ...

    async def settle(self, reservation: UUID, settlement: Settlement) -> bool: ...


async def read_body(request: Request, max_bytes: int) -> bytes:
    body = bytearray()
    async for piece in request.stream():
        body += piece
        if len(body) > max_bytes:
            raise GatewayError(
                ErrorCode.REQUEST_TOO_LARGE,
                f"a request can have at most {max_bytes} bytes",
            )
    return bytes(body)


async def wait_for_hang_up(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def run_until_hang_up(
    receive: Receive,
    coroutine: Coroutine[object, object, None],
) -> bool:
    work = asyncio.create_task(coroutine)
    hang_up = asyncio.create_task(wait_for_hang_up(receive))
    try:
        await asyncio.wait({work, hang_up}, return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            work.result()
            return True
    finally:
        work.cancel()
        hang_up.cancel()
        await asyncio.wait({work, hang_up})
    return False


class Reply:
    def __init__(self, send: Send, media_type: bytes) -> None:
        self.send = send
        self.media_type = media_type
        self.started_at: float | None = None
        self.ending = b""

    async def start(self) -> None:
        if self.started_at is None:
            self.started_at = asyncio.get_running_loop().time()
            headers = [
                (b"content-type", self.media_type),
                (b"cache-control", b"no-cache"),
            ]
            if self.media_type == EVENT_STREAM:
                headers.append((b"connection", b"close"))
            await self.send(
                {
                    "type": "http.response.start",
                    "status": HTTPStatus.OK,
                    "headers": headers,
                },
            )

    async def write(self, body: bytes) -> None:
        await self.start()
        await self.send(
            {"type": "http.response.body", "body": body, "more_body": True},
        )

    async def hold_until_the_end(self, body: bytes) -> None:
        await self.start()
        self.ending += body

    async def end(self) -> None:
        await self.send({"type": "http.response.body", "body": self.ending})


@dataclass
class Call:
    chat: ChatRequest
    caller: Caller
    reply: Reply
    came_at: float
    reservation: UUID = field(default_factory=uuid4)
    has_place: bool = False
    version: str | None = None
    usage: Tokens | None = None
    outcome: Outcome = "failed"
    first_text_at: float | None = None

    def settlement(self) -> Settlement:
        started_at = self.reply.started_at
        return Settlement(
            self.outcome,
            self.usage,
            None if started_at is None else started_at - self.came_at,
            asyncio.get_running_loop().time() - self.came_at,
        )

    def seconds_to_first_text(self) -> float | None:
        return None if self.first_text_at is None else self.first_text_at - self.came_at


def platform_full(message: str) -> GatewayError:
    return GatewayError(
        ErrorCode.PLATFORM_FULL,
        message,
        headers={"Retry-After": str(BUSY_SECONDS)},
    )


def quotas_unavailable() -> GatewayError:
    return GatewayError(
        ErrorCode.QUOTAS_UNAVAILABLE,
        "the gateway cannot check quotas right now",
    )


def refuse(error: Refusal) -> GatewayError:
    match error:
        case KeyRevokedError():
            return invalid_key()
        case PlatformFullError():
            return platform_full(str(error))
        case QuotaReachedError():
            return GatewayError(
                ErrorCode(f"{error.limit}_reached"),
                str(error),
                headers={"Retry-After": str(error.wait_seconds)},
            )
        case OverWholeQuotaError():
            return GatewayError(
                ErrorCode.OVER_WHOLE_QUOTA,
                str(error),
            )
        case DatabaseDownError():
            logger.warning("the database could not check a quota: %s", error)
            return quotas_unavailable()


def out_of_time(call: Call) -> GatewayError:
    if call.version:
        return too_slow()
    if call.has_place:
        return platform_full("no slot on the platform was free in time")
    return quotas_unavailable()


async def pass_on(answer: httpx2.Response, call: Call) -> None:
    if not call.chat.stream:
        content, call.usage = await whole_answer(answer)
        await call.reply.write(content)
        call.outcome = "complete"
        return
    has_error = False
    async for event in whole_events(answer):
        chunk = read_chunk(event.data)
        has_error = has_error or chunk.error is not None
        if chunk.is_usage_report:
            call.usage = read_usage(chunk.usage)
            if not call.chat.wants_usage:
                continue
        if call.first_text_at is None and has_text(event.data):
            call.first_text_at = asyncio.get_running_loop().time()
        if has_error or event.data == LAST_DATA:
            await call.reply.hold_until_the_end(event.content)
        else:
            await call.reply.write(event.content)
    if not has_error:
        call.outcome = "complete"


class ChatCompletions:
    def __init__(
        self,
        settings: Settings,
        model: ModelServer,
        quotas: Quotas,
        slots: Slots,
        metrics: Metrics,
    ) -> None:
        self.settings = settings
        self.model = model
        self.quotas = quotas
        self.slots = slots
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        came_at = asyncio.get_running_loop().time()
        deadline = came_at + self.settings.max_seconds
        try:
            async with asyncio.timeout_at(deadline):
                body = await read_body(
                    Request(scope, receive),
                    self.settings.max_body_bytes,
                )
        except ClientDisconnect:
            scope["result"] = "hung_up"
            return
        except TimeoutError:
            raise GatewayError(
                ErrorCode.REQUEST_TIMEOUT,
                "the request took too long to arrive",
            ) from None
        chat = parse_chat(body)
        if chat.model != self.settings.model_name:
            raise GatewayError(
                ErrorCode.MODEL_NOT_FOUND,
                "the gateway has no model with that name, see /v1/models",
                "model",
            )
        check_answer_limit(chat, self.settings.max_answer_tokens)
        reply = Reply(send, EVENT_STREAM if chat.stream else JSON)
        call = Call(chat, scope["caller"], reply, came_at)
        try:
            is_answered = await run_until_hang_up(receive, self.answer(call, deadline))
        finally:
            scope["result"] = RESULTS[call.outcome]
            await self.finish(call)
        if is_answered:
            await reply.end()

    async def answer(self, call: Call, deadline: float) -> None:
        try:
            async with asyncio.timeout_at(deadline):
                version, answer_tokens = await self.reserve(call)
                call.version = version
                async with self.model.post(
                    version,
                    "/v1/chat/completions",
                    call.chat.for_model(answer_tokens),
                    {"Generation-Id": str(call.reservation)},
                ) as answer:
                    await pass_on(answer, call)
        except asyncio.CancelledError:
            if call.outcome != "complete":
                call.outcome = "hung_up"
            raise
        except (GatewayError, TimeoutError) as caught:
            error = caught if isinstance(caught, GatewayError) else out_of_time(call)
            if error.status == HTTPStatus.GATEWAY_TIMEOUT:
                call.outcome = "timed_out"
            if error.code == ErrorCode.REFUSED_BY_MODEL:
                call.version = None
            if call.reply.started_at is None:
                raise error from None
            await call.reply.hold_until_the_end(as_event(error.body))

    async def reserve(self, call: Call) -> tuple[str, int]:
        try:
            while True:
                with suppress(ReleaseChangedError):
                    return await self.get_slot(call)
        except (
            DatabaseDownError,
            KeyRevokedError,
            OverWholeQuotaError,
            PlatformFullError,
            QuotaReachedError,
        ) as error:
            call.has_place = False
            raise refuse(error) from None

    async def get_slot(self, call: Call) -> tuple[str, int]:
        call.version = None
        choice, prompt_tokens = await self.choose_version(call)
        call.version = None
        answer_tokens = fit_answer(
            call.chat,
            prompt_tokens,
            self.settings.max_answer_tokens,
            self.settings.max_context_tokens,
        )
        call.has_place = True
        while True:
            if await self.quotas.reserve(
                call.reservation,
                call.caller,
                choice,
                Tokens(prompt_tokens, answer_tokens),
            ):
                return choice.version, answer_tokens
            await asyncio.sleep(QUEUE_POLL_SECONDS)

    async def choose_version(self, call: Call) -> tuple[Choice, int]:
        release = await self.quotas.find_release()
        if release.candidate and randbelow(100) < release.candidate_share:
            choice = Choice(release.candidate, release)
            try:
                return choice, await self.count_tokens(call, choice)
            except GatewayError as error:
                if error.code != ErrorCode.MODEL_UNAVAILABLE:
                    raise
                logger.warning(
                    "version %s is not ready, so a chat goes to %s",
                    release.candidate,
                    release.active,
                )
        choice = Choice(release.active, release)
        return choice, await self.count_tokens(call, choice)

    async def count_tokens(self, call: Call, choice: Choice) -> int:
        call.version = choice.version
        counting = asyncio.create_task(
            self.model.count_tokens(choice.version, call.chat.prompt()),
        )
        try:
            while not (await asyncio.wait({counting}, timeout=KEEP_SECONDS))[0]:
                with suppress(DatabaseDownError):
                    if await self.quotas.keep_place(call.reservation) != choice.release:
                        raise ReleaseChangedError
            return counting.result()
        finally:
            counting.cancel()
            await asyncio.wait({counting})

    async def finish(self, call: Call) -> None:
        settlement = call.settlement()
        if call.version:
            self.metrics.count_chat(
                call.version,
                settlement,
                call.seconds_to_first_text(),
            )
        if not call.has_place:
            return
        try:
            has_slot = await self.quotas.settle(call.reservation, settlement)
        except DatabaseDownError as error:
            logger.warning(
                "the database could not settle a request, so it is charged in full: %s",
                error,
            )
            return
        if has_slot:
            await self.slots.release(call.reservation)
