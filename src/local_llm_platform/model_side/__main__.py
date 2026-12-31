import argparse
import asyncio
import logging
import os
import re
import signal
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, override

import httpx2
import uvicorn
from pydantic import HttpUrl, TypeAdapter, ValidationError

from local_llm_platform.model_side import vllm
from local_llm_platform.model_side.generations import Generations
from local_llm_platform.model_side.gpu import GpuTime
from local_llm_platform.model_side.relay import Relay
from local_llm_platform.model_side.supervisor import OrderDesk, Supervisor
from local_llm_platform.releases.versions import read_pinned_versions

if TYPE_CHECKING:
    import socket
    from collections.abc import Generator

    from local_llm_platform.model_side.supervisor import ReadOrders

FINISH_SECONDS = 10
ORDERS_SECONDS = 5
HIGHEST_PORT = 65535
KEY = re.compile(r"[!-~]{32,}")

logger = logging.getLogger("model side")


class Server(uvicorn.Server):
    @override
    @contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


def main() -> None:
    logging.basicConfig(format="%(name)s: %(message)s")
    logger.setLevel(logging.INFO)
    parser = argparse.ArgumentParser(
        prog="python -m local_llm_platform.model_side",
        description="Run the model versions that the cluster orders, each in a vLLM "
        "of its own, and the relay in front of them. Ctrl-C stops everything.",
    )
    parser.add_argument("--port", type=int, default=8100, help="the relay's port")
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--orders",
        type=_address,
        default="http://127.0.0.1:8081",
        metavar="URL",
        help="where the gateways answer /orders",
    )
    source.add_argument(
        "--alone",
        action="store_true",
        help="run the first pinned version without asking a cluster",
    )
    parser.add_argument(
        "--time-limit",
        type=int,
        default=120,
        metavar="SECONDS",
        help="the longest time a request may take",
    )
    parser.add_argument(
        "--stop-limit",
        type=int,
        default=10,
        metavar="SECONDS",
        help="the longest time vLLM may take to end a generation, or to count the "
        "tokens of a short prompt, before a restart",
    )
    arguments = parser.parse_args()
    if not 0 <= arguments.port <= HIGHEST_PORT:
        parser.error(f"--port has to be from 0 to {HIGHEST_PORT}")
    if min(arguments.time_limit, arguments.stop_limit) < 1:
        parser.error("--time-limit and --stop-limit have to be at least 1 second")
    relay_key = _read_key("RELAY_KEY")
    orders_key = "" if arguments.alone else _read_key("SUPERVISOR_KEY")
    if orders_key == relay_key:
        sys.exit("SUPERVISOR_KEY has to be another key than RELAY_KEY")
    sys.exit(asyncio.run(_run(relay_key, orders_key, arguments)))


def _address(text: str) -> str:
    try:
        return str(TypeAdapter(HttpUrl).validate_python(text))
    except ValidationError:
        message = "write the whole address, such as http://127.0.0.1:8081"
        raise argparse.ArgumentTypeError(message) from None


def _read_key(name: str) -> str:
    key = os.environ.get(name, "")
    if not KEY.fullmatch(key):
        sys.exit(f"Set {name} to at least 32 characters, without spaces")
    return key


async def _serve(
    config: uvicorn.Config,
    listener: socket.socket,
    supervisor: Supervisor,
    read: ReadOrders,
) -> str | None:
    stop = asyncio.Event()
    if sys.platform != "win32":
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            asyncio.get_running_loop().add_signal_handler(number, stop.set)
    server = Server(config)
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    following = asyncio.create_task(supervisor.follow(read))
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait(
        {serving, following, stopping},
        return_when=asyncio.FIRST_COMPLETED,
    )
    supervisor.stop()
    if not serving.done():
        logger.info("stopping, answers get %d seconds to finish", FINISH_SECONDS)
        server.should_exit = True
        await asyncio.wait({serving})
    following.cancel()
    served, followed = await asyncio.gather(serving, following, return_exceptions=True)
    for part, result in (("relay", served), ("supervisor", followed)):
        if isinstance(result, Exception):
            return f"the {part} failed: {result!r}"
    if isinstance(followed, str):
        return followed
    return None if stop.is_set() else "the relay ended by itself"


async def _run(relay_key: str, orders_key: str, arguments: argparse.Namespace) -> int:
    port = arguments.port or vllm.free_port()
    state_folder = Path.home() / ".local/state/local-llm-platform"
    relay = Relay(
        Generations(state_folder / f"refused-{port}"),
        relay_key,
        arguments.time_limit,
        GpuTime().read_seconds,
    )
    config = uvicorn.Config(
        relay,
        host="127.0.0.1",
        port=port,
        ws="none",
        lifespan="off",
        log_level="warning",
        access_log=False,
        proxy_headers=False,
        server_header=False,
        date_header=False,
        timeout_graceful_shutdown=FINISH_SECONDS,
    )
    try:
        listener = config.bind_socket()
    except SystemExit:
        sys.exit(
            f"The relay cannot listen on port {port}. The error above says why. If the "
            "address is in use, another supervisor may still run. See what has the "
            f"port with: lsof -nP -iTCP:{port} -sTCP:LISTEN. Stop that program first, "
            "or choose another port with --port",
        )
    supervisor = Supervisor(
        relay,
        read_pinned_versions(),
        Path.home(),
        vllm.groups_folder(state_folder, port),
        arguments.stop_limit,
        f"http://127.0.0.1:{port}",
    )
    async with httpx2.AsyncClient(
        base_url=arguments.orders,
        headers={"Authorization": f"Bearer {orders_key}"},
        timeout=ORDERS_SECONDS,
        trust_env=False,
    ) as client:
        read = supervisor.order_first if arguments.alone else OrderDesk(client).read
        try:
            await vllm.wait_until_none_is_left(state_folder, port)
            problem = await _serve(config, listener, supervisor, read)
        except vllm.StillRunningError as error:
            problem = str(error)
    if problem:
        logger.error(problem)
        return 1
    return 0


if __name__ == "__main__":
    main()
