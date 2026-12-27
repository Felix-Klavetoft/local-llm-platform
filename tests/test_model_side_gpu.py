import asyncio
import plistlib
import sys
from datetime import UTC, datetime
from typing import Any
lazy from pathlib import Path

import pytest

from local_llm_platform.model_side import gpu

type Node = dict[str, Any]

NOT_KEPT_BY_PLISTLIB = [
    b"<array><uint64>5</uint64></array>",
    b"<array>5</array>",
    b'<array IDREF="3"/>',
    b"<array>&five;</array>",
    b"<array/><key>AppUsage</key><array/>",
    b"<array/><key>IOServiceState</key><integer>%d</integer>" % 2**64,
    b"<array/><key>New</key>" + b"<array>" * 1000 + b"</array>" * 1000,
    *(
        b"<array><dict><key>accumulatedGPUTime</key>%b</dict></array>" % time
        for time in (
            b"<set><integer>5</integer></set>",
            b"<integer>5</integer><uint64>5</uint64>",
            b"<integer>5</integer>5",
        )
    ),
]
FAIL = "import sys; print(sys.argv[1]); sys.exit(1)"
SHOW_FILE = "import pathlib, sys; print(pathlib.Path(sys.argv[1]).read_text())"


def program(number: object, *nanoseconds: object) -> Node:
    queues = [{"API": "Metal", "accumulatedGPUTime": each} for each in nanoseconds]
    return {
        "IORegistryEntryID": number,
        "IOUserClientCreator": f"pid {number}, made-up-program",
        "AppUsage": queues,
    }


def snapshot(*programs: Node) -> bytes:
    accelerator = {
        "IORegistryEntryID": 100,
        "PerformanceStatistics": {"Device Utilization %": 0},
        "IORegistryEntryChildren": list(programs),
    }
    return plistlib.dumps([accelerator])


def read_all(folder: Path, *outputs: bytes) -> list[list[str]]:
    file = folder / "ioreg"
    time = gpu.GpuTime([sys.executable, "-c", SHOW_FILE, str(file)])

    async def read() -> list[list[str]]:
        seen: list[list[str]] = []
        for output in outputs:
            file.write_bytes(output)
            seen.append(shown(await time.read_seconds()))
        return seen

    return asyncio.run(read())


def shown(seconds: float | None) -> list[str]:
    lines = gpu.render(seconds).decode().splitlines()
    return [line for line in lines if not line.startswith("#")]


def test_the_time_of_every_program_adds_up_and_never_falls(tmp_path: Path) -> None:
    first = program(1, 7_000_000_000, 1_000_000_000)
    grown = program(1, 8_000_000_000, 1_500_000_000)
    fewer = program(1, 8_000_000_000)
    other = program(2, 5_000_000_000)
    new = program(3, 250_000_000)
    idle = program(4)

    assert read_all(
        tmp_path,
        snapshot(first, other, idle),
        snapshot(first, other, idle),
        snapshot(grown, new, idle),
        snapshot(grown, other, new, idle),
        snapshot(fewer, other, new, idle),
    ) == [
        ["mac_gpu_busy_seconds_total 0.0"],
        ["mac_gpu_busy_seconds_total 0.0"],
        ["mac_gpu_busy_seconds_total 1.75"],
        ["mac_gpu_busy_seconds_total 1.75"],
        ["mac_gpu_busy_seconds_total 1.75"],
    ]


@pytest.mark.parametrize(
    "unknown",
    [
        b"",
        b"no GPU",
        snapshot({"created": datetime(2026, 1, 1, tzinfo=UTC)}).replace(b"2026", b""),
        plistlib.dumps(program(1, 9_000_000_000)),
        plistlib.dumps([]),
        b"<plist><key>AppUsage</key></plist>",
        snapshot(program(1, 9_000_000_000)).replace(b"UTF-8", b"unknown"),
        snapshot(),
        snapshot({"AppUsage": []}),
        snapshot(program("1", 9_000_000_000)),
        snapshot(program(1, 9_000_000_000), program(1, 9_000_000_000)),
        snapshot({"IORegistryEntryID": 1}),
        snapshot(program(1) | {"AppUsage": 9_000_000_000}),
        snapshot(program(1) | {"AppUsage": [9_000_000_000]}),
        snapshot(program(1) | {"AppUsage": [{}]}),
        snapshot(program(1) | {"IORegistryEntryChildren": [program(2)]}),
        *(snapshot(program(1, time)) for time in (True, -1, 4.2, "42", 10**18)),
        *(
            snapshot(program(1)).replace(b"<array/>", usage)
            for usage in NOT_KEPT_BY_PLISTLIB
        ),
    ],
)
def test_a_time_in_another_format_is_missing_and_not_zero(
    tmp_path: Path,
    unknown: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    before = snapshot(program(1, 1_000_000_000))
    after = snapshot(program(1, 3_000_000_000))

    assert read_all(tmp_path, before, unknown, after) == [
        ["mac_gpu_busy_seconds_total 0.0"],
        [],
        ["mac_gpu_busy_seconds_total 2.0"],
    ]
    assert caplog.messages == [
        "ioreg gave the GPU time in a format that is not known",
    ]


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (["no-such-program"], "FileNotFoundError"),
        ([sys.executable, "-c", "import time; time.sleep(60)"], "TimeoutError"),
        (
            [sys.executable, "-c", FAIL, snapshot(program(1, 1)).decode()],
            "ChildProcessError",
        ),
    ],
)
def test_an_ioreg_that_is_missing_slow_or_fails_gives_no_time(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    command: list[str],
    reason: str,
) -> None:
    monkeypatch.setattr(gpu, "READ_SECONDS", 1)

    assert shown(asyncio.run(gpu.GpuTime(command).read_seconds())) == []
    assert caplog.messages == [f"ioreg could not read the GPU: {reason}"]
