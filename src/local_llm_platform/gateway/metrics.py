import logging
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Protocol, get_args

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    generate_latest,
)
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.routing import Route

from local_llm_platform.gateway.errors import ErrorCode, GatewayError
from local_llm_platform.gateway.traces import OTHER
from local_llm_platform.keys.quotas import Outcome, Tokens
from local_llm_platform.keys.store import DatabaseDownError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from starlette.requests import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from local_llm_platform.keys.quotas import PlatformChats, Settlement
    from local_llm_platform.releases.state import Release

NO_STATUS = "none"
RESULTS: dict[Outcome, str] = {
    "complete": "complete",
    "hung_up": "hung_up",
    "timed_out": ErrorCode.MODEL_TIMEOUT,
    "failed": ErrorCode.MODEL_UNAVAILABLE,
}
SECONDS = (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1800)

logger = logging.getLogger("gateway")


class ChatCounter(Protocol):
    async def count_chats(self) -> PlatformChats: ...

    async def find_release(self) -> Release: ...


class Metrics:
    def __init__(self) -> None:
        disable_created_metrics()
        self.registry = CollectorRegistry()
        Gauge(
            "process_start_time_seconds",
            "When this gateway began to count, in seconds since 1970.",
            registry=self.registry,
        ).set(time.time())
        self.requests = Counter(
            "llm_gateway_requests",
            "Requests under /v1 that ended in this gateway.",
            ["path", "status", "result"],
            registry=self.registry,
        )
        self.first_text = Histogram(
            "llm_gateway_first_text_seconds",
            "From the whole request to the first text of a streamed answer.",
            ["version", "outcome"],
            buckets=SECONDS,
            registry=self.registry,
        )
        self.chat_seconds = Histogram(
            "llm_gateway_chat_seconds",
            "From the whole request to the end of a chat that reached a version.",
            ["version", "outcome"],
            buckets=SECONDS,
            registry=self.registry,
        )
        self.tokens = Counter(
            "llm_gateway_tokens",
            "Tokens that the model server reported to this gateway.",
            ["version", "kind"],
            registry=self.registry,
        )

    def show_version_from_zero(self, version: str) -> None:
        for outcome in get_args(Outcome.__value__):
            self.first_text.labels(version, outcome)
            self.chat_seconds.labels(version, outcome)
        for kind in Tokens._fields:
            self.tokens.labels(version, kind)

    def show_requests_from_zero(self, paths: Iterable[str]) -> None:
        for path in paths:
            for status, result in known_answers():
                self.requests.labels(path, status, result)

    def count_chat(
        self,
        version: str,
        settlement: Settlement,
        seconds_to_first_text: float | None,
    ) -> None:
        self.chat_seconds.labels(version, settlement.outcome).observe(
            settlement.seconds_total,
        )
        if seconds_to_first_text is not None:
            self.first_text.labels(version, settlement.outcome).observe(
                seconds_to_first_text,
            )
        if settlement.usage:
            for kind, count in settlement.usage._asdict().items():
                self.tokens.labels(version, kind).inc(count)

    def render(self, chats: PlatformChats | None) -> bytes:
        shared = CollectorRegistry()
        if chats:
            Gauge(
                "llm_platform_running_chats",
                "Slots taken on the whole platform. Each gateway reports the same.",
                registry=shared,
            ).set(chats.running)
            Gauge(
                "llm_platform_waiting_chats",
                "Chats in the platform's queue, and one more while a place is kept for "
                "a refused client. Each gateway reports the same.",
                registry=shared,
            ).set(chats.waiting)
            Gauge(
                "llm_platform_waiting_chats_limit",
                "Places in the platform's queue. Each gateway reports the same.",
                registry=shared,
            ).set(chats.waiting_limit)
        return generate_latest(self.registry) + generate_latest(shared)


def describe(error: Exception) -> tuple[int, str]:
    match error:
        case GatewayError():
            return error.status, error.code
        case HTTPException():
            return error.status_code, HTTPStatus(error.status_code).name.lower()
        case _:
            return ErrorCode.INTERNAL_ERROR.status, ErrorCode.INTERNAL_ERROR


def known_answers() -> set[tuple[int | str, str]]:
    from_router = (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED)
    return {
        *((code.status, code) for code in ErrorCode),
        *((HTTPStatus.OK, result) for result in RESULTS.values()),
        *(describe(HTTPException(status)) for status in from_router),
        (HTTPStatus.OK, ErrorCode.INTERNAL_ERROR),
        (HTTPStatus.TEMPORARY_REDIRECT, "complete"),
        (NO_STATUS, "hung_up"),
    }


class CountRequests:
    def __init__(self, app: ASGIApp, metrics: Metrics, paths: frozenset[str]) -> None:
        self.app = app
        self.metrics = metrics
        self.paths = paths
        metrics.show_requests_from_zero({*paths, OTHER})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"] if scope["path"] in self.paths else OTHER
        status: int | str = NO_STATUS

        async def send_on(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        scope["result"] = "complete"
        try:
            await self.app(scope, receive, send_on)
        except Exception as error:
            error_status, scope["result"] = describe(error)
            if status == NO_STATUS:
                status = int(error_status)
            raise
        finally:
            self.metrics.requests.labels(path, status, scope["result"]).inc()


def metrics_route(metrics: Metrics, store: ChatCounter) -> Route:
    async def show(_request: Request) -> Response:
        try:
            for version in (await store.find_release()).versions:
                metrics.show_version_from_zero(version)
            chats = await store.count_chats()
        except DatabaseDownError as error:
            logger.warning("the database could not count the chats: %s", error)
            chats = None
        return Response(metrics.render(chats), media_type=CONTENT_TYPE_LATEST)

    return Route("/metrics", show)
