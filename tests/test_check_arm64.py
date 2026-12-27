import sys
import tarfile
from io import BytesIO
lazy from pathlib import Path

import pytest

from integration.parts import run

X86 = b"\x7fELF" + bytes(14) + b"\x3e\x00"
ARM64 = b"\x7fELF" + bytes(14) + b"\xb7\x00"
PYTHON = "usr/local/bin/python3.15"
LIBRARY = "app/.venv/core.cpython-315-aarch64-linux-gnu.so"


@pytest.mark.parametrize(
    ("files", "code", "message"),
    [
        ({PYTHON: ARM64, LIBRARY: ARM64, "etc/hostname": b"made-up"}, 0, ""),
        ({PYTHON: X86, LIBRARY: ARM64}, 1, "1 of 2 programs"),
        ({PYTHON: ARM64, LIBRARY: X86}, 1, "1 of 2 programs"),
        ({LIBRARY: ARM64}, 1, "no Python"),
        ({f"{PYTHON}-config": ARM64, LIBRARY: ARM64}, 1, "no Python"),
    ],
)
def test_only_an_image_with_python_and_all_programs_for_arm64_passes(
    tmp_path: Path,
    files: dict[str, bytes],
    code: int,
    message: str,
) -> None:
    with tarfile.open(tmp_path / "files.tar", "w") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, BytesIO(content))

    checked = run(
        sys.executable,
        "scripts/check_arm64.py",
        str(tmp_path / "files.tar"),
    )

    assert checked.code == code, checked.err
    assert message in checked.err
