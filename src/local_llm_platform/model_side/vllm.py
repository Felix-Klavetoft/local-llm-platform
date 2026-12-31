import asyncio
import hashlib
import logging
import os
import signal
import socket
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import httpx2
from pydantic import BaseModel, Field, ValidationError

if TYPE_CHECKING:
    from asyncio.subprocess import Process
    from collections.abc import AsyncGenerator

    from local_llm_platform.releases.versions import ModelVersion

INSIDE_VLLM = Path(__file__).resolve().parent / "inside_vllm"
SERVED_NAME = "mlx-community/Qwen3-4B-Instruct-2507-4bit"
ENVIRONMENT = Path("trials/vllm/.venv")
PROGRAM = ENVIRONMENT / "bin" / "vllm"
PACKAGES = ENVIRONMENT / "lib" / "python3.12" / "site-packages"
STOP_SECONDS = 20
KILL_POLLS = 100
KILL_POLL_SECONDS = 0.1
READY_POLL_SECONDS = 0.5
SHA256_LENGTH = 64
END_WITH_SUPERVISOR = """
exec 3<&0 </dev/null
{ read -r _ <&3; kill -9 0; } &
exec "$@" 3<&-
"""

logger = logging.getLogger("model side")


class StillRunningError(Exception):
    pass


class TokenCount(BaseModel):
    count: Annotated[int, Field(strict=True, ge=0)]


def model_folder(home: Path, version: ModelVersion) -> Path:
    repository = f"models--{version.repository.replace('/', '--')}"
    hub = home / ".cache/huggingface/hub"
    return hub / repository / "snapshots" / version.revision


def needed_paths(home: Path, version: ModelVersion) -> list[Path]:
    engine = version.engine.model_dump().items()
    return [
        PROGRAM,
        *(PACKAGES / f"{package}-{number}.dist-info" for package, number in engine),
        model_folder(home, version),
    ]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def connect(port: int, key: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Authorization": f"Bearer {key}", "Accept-Encoding": "identity"},
        timeout=None,
        limits=httpx2.Limits(max_connections=None, max_keepalive_connections=0),
        trust_env=False,
    )


def _has_checksum(file: Path, checksum: str) -> bool:
    try:
        with file.open("rb") as content:
            if len(checksum) == SHA256_LENGTH:
                return hashlib.file_digest(content, "sha256").hexdigest() == checksum
            whole = content.read()
    except OSError:
        return False
    header = b"blob %d\0" % len(whole)
    return hashlib.sha1(header + whole, usedforsecurity=False).hexdigest() == checksum


def find_problem(home: Path, version: ModelVersion) -> str | None:
    folder = model_folder(home, version)
    checksums = {folder / file.name: file.checksum for file in version.files}
    for needed in (*needed_paths(home, version), *checksums):
        if not needed.exists():
            return f"{needed} is missing. The README says how to install it"
    for file, checksum in checksums.items():
        if not _has_checksum(file, checksum):
            return (
                f"{file.resolve()} is damaged. Delete it and download the model again"
            )
    for file in folder.iterdir():
        if file not in checksums:
            return f"{file} is not a file that git pins. Delete it"
    return None


def _exists(group: int) -> bool:
    if sys.platform != "win32":
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
    return True


def _read_left(state_folder: Path, port: int) -> dict[Path, int]:
    left = [
        *state_folder.glob(f"vllm-{port}"),
        *groups_folder(state_folder, port).glob("[!.]*"),
    ]
    return {file: int(file.read_text()) for file in left}


def groups_folder(state_folder: Path, port: int) -> Path:
    return state_folder / f"running-{port}"


async def wait_until_none_is_left(state_folder: Path, port: int) -> None:
    for file, group in _read_left(state_folder, port).items():
        for _ in range(KILL_POLLS):
            if not _exists(group):
                break
            await asyncio.sleep(KILL_POLL_SECONDS)
        else:
            message = (
                f"process group {group} of an earlier run still exists. "
                f"See what it is with: pgrep -lg {group}. If it is vLLM, stop it with: "
                f"kill -9 -{group}. If it is something else, delete {file}"
            )
            raise StillRunningError(message)
        _forget(file)


def _forget(group_file: Path) -> None:
    try:
        group_file.unlink(missing_ok=True)
    except OSError as error:
        logger.warning("the file of a vLLM that has ended stays: %s", error)


def _write(group_file: Path, group: int) -> None:
    unfinished = group_file.with_name(f".{group_file.name}")
    try:
        group_file.parent.mkdir(parents=True, exist_ok=True)
        unfinished.write_text(str(group))
        unfinished.replace(group_file)
    except OSError as error:
        raise OSError(error.errno, error.strerror, str(group_file)) from None


@asynccontextmanager
async def running(
    home: Path,
    version: ModelVersion,
    port: int,
    key: str,
    group_file: Path,
) -> AsyncGenerator[Process]:
    ours, guarded = socket.socketpair()
    with ours:
        with guarded:
            process = await _start(home, version, port, key, guarded)
        try:
            _write(group_file, process.pid)
            yield process
        finally:
            await _stop(process)
            _forget(group_file)


async def _start(
    home: Path,
    version: ModelVersion,
    port: int,
    key: str,
    guarded: socket.socket,
) -> Process:
    return await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        END_WITH_SUPERVISOR,
        "vllm",
        PROGRAM,
        "serve",
        model_folder(home, version),
        f"--served-model-name={SERVED_NAME}",
        "--host=127.0.0.1",
        f"--port={port}",
        *(
            f"--{name.replace('_', '-')}={value}"
            for name, value in version.settings.model_dump().items()
        ),
        "--language-model-only",
        "--no-enable-prefix-caching",
        "--disable-uvicorn-access-log",
        "--middleware=generation_status.GenerationStatus",
        env={
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(INSIDE_VLLM),
            "VLLM_API_KEY": key,
            "VLLM_NO_USAGE_STATS": "1",
            "GLOO_SOCKET_IFNAME": "lo0",
            "HF_HUB_OFFLINE": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "no_proxy": "*",
        },
        stdin=guarded.fileno(),
        start_new_session=True,
    )


async def wait_until_ready(client: httpx2.AsyncClient) -> None:
    prompt = {"model": SERVED_NAME, "prompt": "Ready?"}
    while True:
        with suppress(httpx2.HTTPError, ValidationError):
            health = await client.get("/health")
            count = await client.post("/tokenize", json=prompt)
            if health.is_success and count.is_success:
                TokenCount.model_validate_json(count.content)
                return
        await asyncio.sleep(READY_POLL_SECONDS)


async def _stop(process: Process) -> None:
    with suppress(ProcessLookupError):
        process.terminate()
    with suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), STOP_SECONDS)
    if sys.platform != "win32":
        with suppress(ProcessLookupError):
            for _ in range(KILL_POLLS):
                with suppress(PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                await asyncio.sleep(KILL_POLL_SECONDS)
            message = f"process group {process.pid} of vLLM does not end"
            raise StillRunningError(message)
    await process.wait()
