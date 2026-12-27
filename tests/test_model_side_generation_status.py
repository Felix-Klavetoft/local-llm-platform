import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest

from local_llm_platform.model_side.inside_vllm.generation_status import GenerationStatus
from tests.fake_engine import FakeEngine, with_engine

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send


async def call(app: ASGIApp, path: str, generation: str = "") -> tuple[int, bytes]:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    headers = [(b"x-request-id", generation.encode())] if generation else []
    scope: dict[str, Any] = {"type": "http", "path": path, "headers": headers}
    await app(scope, receive, send)
    return sent[0]["status"], sent[1]["body"]


async def answer(_scope: Scope, _receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"text"})


async def has_ended(app: ASGIApp, generation: str) -> bool:
    status, body = await call(app, f"/generations/{generation}")
    assert status == 200
    return json.loads(body)["ended"]


def test_a_generation_that_arrives_after_it_was_called_ended_is_refused() -> None:
    async def run() -> None:
        app = with_engine(GenerationStatus(answer), FakeEngine())
        assert await call(app, "/v1/chat/completions", "one") == (200, b"text")
        assert await has_ended(app, "one")
        status, _ = await call(app, "/v1/chat/completions", "one")
        assert status == 409

    asyncio.run(run())


@pytest.mark.parametrize("part", ["", "-0123abcd-beam-1"])
def test_a_generation_that_the_engine_still_has_a_part_of_has_not_ended(
    part: str,
) -> None:
    async def run() -> None:
        engine = FakeEngine()
        app = with_engine(GenerationStatus(answer), engine)
        with engine.generating(f"one.{part}"):
            await call(app, "/v1/chat/completions", "one.")
            assert not await has_ended(app, "one.")
        assert await has_ended(app, "one.")

    asyncio.run(run())
