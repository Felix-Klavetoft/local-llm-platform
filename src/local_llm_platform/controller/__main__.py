import asyncio
import logging
import os
import sys
from typing import TYPE_CHECKING

from pydantic import ValidationError

from local_llm_platform.controller.book import own_releases
from local_llm_platform.controller.measurements import Prometheus
from local_llm_platform.controller.metrics import Metrics
from local_llm_platform.controller.model import Model
from local_llm_platform.controller.requests import Requests, read_requests
from local_llm_platform.controller.settings import Settings
from local_llm_platform.controller.steps import Controller
from local_llm_platform.gateway.side_port import serve_beside
from local_llm_platform.keys.store import DATABASE_ERRORS
from local_llm_platform.releases.versions import read_pinned_versions

if TYPE_CHECKING:
    from local_llm_platform.controller.book import ReleaseBook

RETRY_SECONDS = 2

logger = logging.getLogger("release controller")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    for noisy in ("httpx2", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        settings = Settings.model_validate(dict(os.environ))
        requests = read_requests(settings.requests)
    except (OSError, ValidationError) as error:
        sys.exit(f"release controller: {error}")
    asyncio.run(_run(settings, requests))


async def _run(settings: Settings, requests: Requests) -> None:
    metrics = Metrics()
    reported: set[int] = set()
    async with serve_beside(
        settings.metrics_host,
        settings.metrics_port,
        metrics.route(),
    ):
        while True:
            try:
                await _follow(settings, requests, metrics, reported)
            except* DATABASE_ERRORS as errors:
                causes = ", ".join(map(repr, errors.exceptions))
                logger.warning("starting again after %s", causes)
            await asyncio.sleep(RETRY_SECONDS)


async def _follow(
    settings: Settings,
    requests: Requests,
    metrics: Metrics,
    reported: set[int],
) -> None:
    model = Model(
        str(settings.model_url),
        settings.model_key.get_secret_value(),
        settings.model_name,
    )
    prometheus = Prometheus(str(settings.prometheus_url))
    url = str(settings.database_url.get_secret_value())
    async with (
        model.server.client,
        prometheus.client,
        own_releases(url, requests) as book,
        asyncio.TaskGroup() as tasks,
    ):
        logger.info("owns the releases with number %d", book.owner)
        tasks.create_task(_show(book, metrics, settings.poll_seconds))
        replaced = await book.find_replaced(requests)
        for number in sorted(replaced - reported):
            logger.warning(
                "request %d in git, for %s, never starts, because another request "
                "has used its number. Give it a new number",
                number,
                requests[number].version,
            )
        reported |= replaced
        controller = Controller(
            book,
            model,
            prometheus,
            requests,
            read_pinned_versions(),
        )
        while True:
            await controller.advance()
            await asyncio.sleep(settings.poll_seconds)


async def _show(book: ReleaseBook, metrics: Metrics, seconds: float) -> None:
    try:
        while True:
            metrics.show(await book.show())
            await asyncio.sleep(seconds)
    finally:
        metrics.clear()


if __name__ == "__main__":
    main()
