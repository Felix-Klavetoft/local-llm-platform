import asyncio
from typing import TYPE_CHECKING

import httpx2
import pytest

from local_llm_platform.gateway.errors import ErrorCode, GatewayError
from local_llm_platform.gateway.model_server import whole_events

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

STREAM = """: ping

event: message
data: {"text": "a\u2028b"}

data: {"text":
data: "c"}


data:[DONE]

"""
EVENTS = [
    b": ping\n\n",
    b'event: message\ndata: {"text": "a\xe2\x80\xa8b"}\n\n',
    b'data: {"text":\ndata: "c"}\n\n',
    b"\n",
    b"data:[DONE]\n\n",
]

each_line_end = pytest.mark.parametrize(
    "line_end",
    [b"\n", b"\r\n", b"\r"],
    ids=["LF", "CRLF", "CR"],
)


def with_line_end(line_end: bytes) -> bytes:
    return STREAM.encode().replace(b"\n", line_end)


def read(pieces: Iterable[bytes]) -> tuple[list[bytes], bool]:
    async def send() -> AsyncGenerator[bytes]:
        for piece in pieces:
            yield piece

    async def collect() -> tuple[list[bytes], bool]:
        events: list[bytes] = []
        try:
            async for event in whole_events(httpx2.Response(200, content=send())):
                events += [event.content]
        except GatewayError:
            return events, False
        return events, True

    return asyncio.run(collect())


@each_line_end
def test_a_stream_gives_the_same_events_wherever_the_network_cuts_it(
    line_end: bytes,
) -> None:
    stream = with_line_end(line_end)
    cuts = [(stream[:cut], stream[cut:]) for cut in range(len(stream))]
    single_bytes = [bytes([byte]) for byte in stream]

    for pieces in [*cuts, single_bytes]:
        assert read(pieces) == (EVENTS, True)


@each_line_end
def test_a_stream_that_ends_early_gives_only_whole_events_and_an_error(
    line_end: bytes,
) -> None:
    stream = with_line_end(line_end)

    for size in range(len(stream) - len(line_end) + 1):
        events, is_complete = read([stream[:size]])

        assert not is_complete
        assert events == EVENTS[: len(events)]
        assert EVENTS[-1] not in events


@each_line_end
def test_an_event_is_passed_on_before_the_next_piece_arrives(line_end: bytes) -> None:
    def break_after_the_first_event() -> Iterable[bytes]:
        yield b"data: 1" + line_end * 2
        raise GatewayError(ErrorCode.MODEL_UNAVAILABLE, "")

    assert read(break_after_the_first_event()) == ([b"data: 1\n\n"], False)


def test_nothing_follows_the_end() -> None:
    assert read([b"data: [DONE]\n\n", b"data: 1\n\n"]) == ([b"data: [DONE]\n\n"], True)


def test_a_byte_order_mark_counts_only_at_the_very_start() -> None:
    marked_end = b"\xef\xbb\xbfdata: [DONE]\n\n"

    for cut in range(4):
        pieces = [marked_end[:cut], marked_end[cut:]]
        assert read(pieces) == ([marked_end], True)
    assert read([b"data: 1\n\n", marked_end]) == (
        [b"data: 1\n\n", marked_end],
        False,
    )
