#!/usr/bin/env python3
import re
import sys
import tarfile
from pathlib import Path

ELF = b"\x7fELF"
MACHINE = slice(18, 20)
ARM64 = (183).to_bytes(2, "little")
PYTHON = re.compile(r"usr/local/bin/python3\.\d+")


def machines(archive: Path) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    with tarfile.open(archive) as files:
        for member in files:
            content = files.extractfile(member) if member.isfile() else None
            header = content.read(MACHINE.stop) if content else b""
            if header.startswith(ELF):
                found[member.name] = header[MACHINE]
    return found


def main() -> None:
    found = machines(Path(sys.argv[1]))
    if not any(PYTHON.fullmatch(name) for name in found):
        sys.exit("the image has no Python program such as /usr/local/bin/python3.15")
    others = [name for name, machine in found.items() if machine != ARM64]
    if others:
        sys.exit(
            f"{len(others)} of {len(found)} programs and libraries"
            f" are not for ARM64: {others[:5]}",
        )
    sys.stdout.write(f"all {len(found)} programs and libraries are for ARM64\n")


if __name__ == "__main__":
    main()
