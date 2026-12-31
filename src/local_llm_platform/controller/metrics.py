from typing import TYPE_CHECKING

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Gauge,
    generate_latest,
)
from starlette.responses import Response
from starlette.routing import Route

if TYPE_CHECKING:
    from starlette.requests import Request

    from local_llm_platform.controller.book import Shown


class Metrics:
    def __init__(self) -> None:
        self._registry = CollectorRegistry()
        self._share = Gauge(
            "llm_release_share_percent",
            "Share of the chats that a model version shall get.",
            ["version"],
            registry=self._registry,
        )
        self._stopped = Gauge(
            "llm_release_stopped",
            "1 when the latest release request that has ended was stopped.",
            ["version", "reason"],
            registry=self._registry,
        )
        self._right_answers = Gauge(
            "llm_release_right_answers",
            "Right answers in a model version's latest whole quality test.",
            ["version"],
            registry=self._registry,
        )

    def clear(self) -> None:
        for gauge in (self._share, self._stopped, self._right_answers):
            gauge.clear()

    def show(self, shown: Shown) -> None:
        self.clear()
        for version, share in shown.shares.items():
            self._share.labels(version).set(share)
        if shown.stopped:
            self._stopped.labels(*shown.stopped).set(1)
        for version, right in shown.right_answers.items():
            self._right_answers.labels(version).set(right)

    def route(self) -> Route:
        async def show(_request: Request) -> Response:
            text = generate_latest(self._registry)
            return Response(text, media_type=CONTENT_TYPE_LATEST)

        return Route("/metrics", show)
