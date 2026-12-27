import asyncio
import logging
import plistlib
from contextlib import suppress
from typing import TYPE_CHECKING
from xml.parsers.expat import ExpatError

from prometheus_client import (
    CollectorRegistry,
    Counter,
    disable_created_metrics,
    generate_latest,
)
from pydantic import BaseModel, Field, TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Sequence

IOREG = ("/usr/sbin/ioreg", "-a", "-r", "-c", "IOAccelerator", "-l")
READ_SECONDS = 2
NANOSECONDS = 1_000_000_000
LONGEST = 10**18

logger = logging.getLogger("model side")


class Queue(BaseModel):
    nanoseconds: int = Field(alias="accumulatedGPUTime", ge=0, lt=LONGEST)


class Program(BaseModel):
    number: int = Field(alias="IORegistryEntryID")
    queues: list[Queue] = Field(alias="AppUsage")
    children: list[object] = Field([], alias="IORegistryEntryChildren", max_length=0)


class Accelerator(BaseModel):
    programs: list[Program] = Field(alias="IORegistryEntryChildren")


ACCELERATORS = TypeAdapter(list[Accelerator])


async def _run(command: Sequence[str]) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(READ_SECONDS):
            output, _ = await process.communicate()
    finally:
        with suppress(ProcessLookupError):
            process.kill()
    if process.returncode:
        raise ChildProcessError(process.returncode)
    return output


def _without_spaces(text: bytes) -> bytes:
    return b"".join(text.split())


def find_gpu_times(output: bytes) -> dict[int, int]:
    try:
        tree = plistlib.loads(output, fmt=plistlib.FMT_XML)
        accelerators = ACCELERATORS.validate_python(tree, strict=True)
        kept = plistlib.dumps(tree, sort_keys=False)
    except (
        AttributeError,
        ExpatError,
        LookupError,
        OverflowError,
        RecursionError,
        ValueError,
    ):
        return {}
    if _without_spaces(kept) != _without_spaces(output):
        return {}
    programs = [program for each in accelerators for program in each.programs]
    times = {
        program.number: sum(queue.nanoseconds for queue in program.queues)
        for program in programs
    }
    return times if len(times) == len(programs) else {}


class GpuTime:
    def __init__(self, command: Sequence[str] = IOREG) -> None:
        self._command = command
        self._times: dict[int, int] = {}
        self._total = 0
        self._one_at_a_time = asyncio.Lock()

    async def read_seconds(self) -> float | None:
        async with self._one_at_a_time:
            try:
                times = find_gpu_times(await _run(self._command))
            except OSError as error:
                logger.warning("ioreg could not read the GPU: %s", type(error).__name__)
                return None
            if not times:
                logger.warning("ioreg gave the GPU time in a format that is not known")
                return None
            if self._times:
                self._total += sum(
                    max(0, time - self._times.get(program, 0))
                    for program, time in times.items()
                )
            self._times |= times
            return self._total / NANOSECONDS


def render(seconds: float | None) -> bytes:
    disable_created_metrics()
    registry = CollectorRegistry()
    if seconds is not None:
        Counter(
            "mac_gpu_busy_seconds",
            "GPU time since the first reading, by the whole Mac and not only vLLM.",
            registry=registry,
        ).inc(seconds)
    return generate_latest(registry)
