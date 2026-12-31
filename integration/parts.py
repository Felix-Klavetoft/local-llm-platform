import asyncio
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
lazy from collections.abc import Callable
lazy from contextlib import AbstractContextManager

import asyncpg
import httpx2

from local_llm_platform.keys.quotas import LOST_AFTER, Outcome, Tokens
from tests import fake_model

if TYPE_CHECKING:
    from collections.abc import Generator
    from datetime import datetime
    from pathlib import Path

POSTGRES_IMAGE = (
    "docker.io/library/postgres:18.7-alpine"
    "@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5"
)
START_SECONDS = 60
CLOCK = """
CREATE SCHEMA clock;
CREATE TABLE clock.time (
    shown timestamptz NOT NULL,
    set_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO clock.time VALUES (now());
CREATE FUNCTION clock.shown_at(moment timestamptz) RETURNS timestamptz
STABLE LANGUAGE sql AS
'SELECT shown FROM clock.time WHERE set_at <= moment ORDER BY set_at DESC LIMIT 1';
CREATE FUNCTION clock.now() RETURNS timestamptz STABLE LANGUAGE sql
AS 'SELECT clock.shown_at(pg_catalog.now())';
CREATE FUNCTION clock.statement_timestamp() RETURNS timestamptz STABLE LANGUAGE sql
AS 'SELECT clock.shown_at(pg_catalog.statement_timestamp())';
GRANT USAGE ON SCHEMA clock TO gateway;
GRANT SELECT ON clock.time TO gateway;
"""
CLOCK_SETTINGS = "&search_path=clock,pg_catalog,public&timezone=Pacific/Kiritimati"
UNLIMITED = 999_999_999
RUNNING_ON = re.compile(r"Uvicorn running on (http://\S+)")
SLOTS_LEFT = """
SELECT slots.team, coalesce(status, $1), taken_at::text
FROM slots LEFT JOIN usage USING (id) ORDER BY taken_at
"""


class Finished(NamedTuple):
    code: int | None
    out: str
    err: str


def run(*command: str, **variables: str) -> Finished:
    async def wait() -> Finished:
        process = await asyncio.create_subprocess_exec(
            *command,
            env=os.environ | variables,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = await process.communicate()
        return Finished(process.returncode, out.decode(), err.decode())

    return asyncio.run(wait())


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def podman(*arguments: str) -> str:
    done = run("podman", *arguments)
    if done.code != 0:
        message = f"podman {arguments[0]} ended with {done.code}: {done.err}"
        raise RuntimeError(message)
    return done.out + done.err


@dataclass(frozen=True)
class Key:
    id: str
    text: str = field(repr=False)

    @property
    def traces(self) -> list[str]:
        digest = sha256(self.text.encode())
        return [self.text, self.text.split("-", 2)[2], digest.hexdigest()]


class Row(NamedTuple):
    status: Outcome | Literal["running", "abandoned"]
    tokens: Tokens
    is_estimated: bool


class Database:
    def __init__(self) -> None:
        self.container = os.environ.get(
            "INTEGRATION_CONTAINER",
            f"local-llm-platform-{os.getpid()}",
        )
        self.password = secrets.token_hex(16)
        self.role_password = secrets.token_hex(16)
        self.port = free_port()
        self.use("postgres")
        self.made_keys: list[Key] = []
        self.key_from_before_the_role: Key

    def use(self, name: str, settings: str = "") -> None:
        address = f"127.0.0.1:{self.port}/{name}?sslmode=disable"
        self.owner_url = f"postgresql://postgres:{self.password}@{address}"
        self.url = f"postgresql://gateway:{self.role_password}@{address}{settings}"
        self.controller_url = f"postgresql://controller:{self.role_password}@{address}"

    def create(self) -> None:
        podman(
            "run",
            "--detach",
            f"--name={self.container}",
            f"--publish=127.0.0.1:{self.port}:5432",
            "--memory=256m",
            f"--env=POSTGRES_PASSWORD={self.password}",
            POSTGRES_IMAGE,
        )

    def tell(self, *arguments: str) -> str:
        return podman(*arguments, self.container)

    def remove(self) -> None:
        self.tell("rm", "--force", "--volumes", "--ignore")

    def dump(self) -> str:
        return podman("exec", self.container, "pg_dump", "--username=postgres")

    def command(self, *arguments: str) -> Finished:
        command = (sys.executable, "-m", "local_llm_platform.keys", *arguments)
        return run(*command, GATEWAY_DATABASE_URL=self.url)

    def command_as_owner(self, *arguments: str, **variables: str) -> Finished:
        command = (sys.executable, "-m", "local_llm_platform.keys", *arguments)
        return run(*command, GATEWAY_DATABASE_URL=self.owner_url, **variables)

    def wait_until_prepared(self, *, with_role: bool = True) -> None:
        names = ("GATEWAY_ROLE_PASSWORD", "CONTROLLER_ROLE_PASSWORD")
        role = dict.fromkeys(names, self.role_password) if with_role else {}
        deadline = time.monotonic() + START_SECONDS
        while (done := self.command_as_owner("prepare", **role)).code != 0:
            if time.monotonic() > deadline:
                raise TimeoutError(done.err)
            time.sleep(0.2)

    def query(self, sql: str, *values: object) -> list[Any]:
        async def ask() -> list[Any]:
            connection = await asyncpg.connect(self.owner_url)
            try:
                if not values:
                    return [await connection.execute(sql)]
                return await connection.fetch(sql, *values)
            finally:
                await connection.close()

        return asyncio.run(ask())

    @contextmanager
    def locked(self, sql: str, value: object) -> Generator[None]:
        with asyncio.Runner() as runner:
            connection = runner.run(asyncpg.connect(self.owner_url))
            try:
                runner.run(connection.execute("BEGIN"))
                runner.run(connection.fetch(sql, value))
                yield
            finally:
                runner.run(connection.close())

    def rows(self, team: str) -> list[Row]:
        found = self.query(
            "SELECT status, prompt_tokens, answer_tokens, is_estimated "
            "FROM usage WHERE team = $1 ORDER BY admitted_at",
            team,
        )
        return [
            Row(status, Tokens(prompt, answer), is_estimated)
            for status, prompt, answer, is_estimated in found
        ]

    def new_team(
        self,
        team: str,
        requests_per_minute: int = UNLIMITED,
        tokens_per_day: int = UNLIMITED,
        concurrent_requests: int = UNLIMITED,
    ) -> Key:
        key = self.new_key("create", team)
        limited = self.command(
            "limit",
            team,
            f"--requests-per-minute={requests_per_minute}",
            f"--tokens-per-day={tokens_per_day}",
            f"--concurrent-requests={concurrent_requests}",
        )
        if limited.code != 0:
            raise RuntimeError(limited.err)
        return key

    def limit_platform(self, running: int, waiting: int) -> None:
        limited = self.command(
            "limit-platform",
            f"--concurrent-requests={running}",
            f"--waiting-requests={waiting}",
        )
        if limited.code != 0:
            raise RuntimeError(limited.err)

    def wait_for_chats(
        self,
        *,
        running: int,
        waiting: int,
        seconds: float = 20,
    ) -> None:
        deadline = time.monotonic() + seconds
        sql = (
            "SELECT (SELECT count(*) FROM slots), count(*) FROM queue "
            "WHERE seen_at > now() - $1::interval"
        )
        while (found := tuple(self.query(sql, LOST_AFTER)[0])) != (running, waiting):
            if time.monotonic() > deadline:
                left = [tuple(slot) for slot in self.query(SLOTS_LEFT, "no row")]
                message = f"{found} chats are running and waiting, slots: {left}"
                raise TimeoutError(message)
            time.sleep(0.05)

    def make_slots_older(self) -> None:
        self.query("UPDATE slots SET taken_at = taken_at - interval '1 day'")

    def new_key(self, *arguments: str) -> Key:
        return self.keep_key(self.command(*arguments))

    def keep_key(self, done: Finished) -> Key:
        if done.code != 0:
            raise RuntimeError(done.err)
        [text] = done.out.splitlines()
        key = Key(text.split("-", 2)[1], text)
        self.made_keys.append(key)
        return key


class DatabaseWithClock(Database):
    def __init__(self, neighbour: Database) -> None:
        self.container = neighbour.container
        self.password = neighbour.password
        self.role_password = neighbour.role_password
        self.port = neighbour.port
        self.made_keys = neighbour.made_keys
        neighbour.query("CREATE DATABASE with_clock")
        self.use("with_clock", CLOCK_SETTINGS)
        self.wait_until_prepared()
        self.query(CLOCK)

    def show_time(self, shown: datetime) -> None:
        self.query("INSERT INTO clock.time VALUES ($1)", shown)


class Gateway(NamedTuple):
    process: subprocess.Popen[bytes]
    client: httpx2.Client
    metrics_url: str


type Launch = Callable[[str], AbstractContextManager[Gateway]]


@contextmanager
def gateway_process(
    database_url: str,
    model_url: str,
    log: Path,
) -> Generator[Gateway]:
    metrics_port = free_port()
    variables = {
        "GATEWAY_METRICS_PORT": str(metrics_port),
        "GATEWAY_DATABASE_URL": database_url,
        "GATEWAY_MODEL_URL": model_url,
        "GATEWAY_MODEL_KEY": fake_model.KEY,
        "GATEWAY_MODEL_NAME": fake_model.MODEL,
    }
    with (
        log.open("w") as output,
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "--factory",
                "local_llm_platform.gateway.app:create_app",
                "--port=0",
                "--log-level=debug",
                "--no-proxy-headers",
            ],
            env=os.environ | variables,
            stdout=output,
            stderr=output,
        ) as server,
    ):
        try:
            deadline = time.monotonic() + START_SECONDS
            while (address := RUNNING_ON.search(log.read_text())) is None:
                if server.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(log.read_text())
                time.sleep(0.05)
            with httpx2.Client(
                base_url=address[1],
                trust_env=False,
                timeout=30,
            ) as client:
                metrics_url = f"http://127.0.0.1:{metrics_port}/metrics"
                yield Gateway(server, client, metrics_url)
        finally:
            server.terminate()


@contextmanager
def gateway(database: Database, model_url: str, log: Path) -> Generator[httpx2.Client]:
    with gateway_process(database.url, model_url, log) as running:
        yield running.client
