import asyncio
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import NamedTuple

import asyncpg
import pytest
lazy import httpx2

from integration.parts import (
    Database,
    Finished,
    Key,
    gateway,
    gateway_process,
    run,
)
from tests.test_gateway import ask, error_code

LONGEST_CHECK_SECONDS = 10


class Answer(NamedTuple):
    asked_at: float
    status: int


def answer(client: httpx2.Client, *keys: Key) -> httpx2.Response:
    return client.post(
        "/v1/chat/completions",
        json=ask("one two"),
        headers=[("Authorization", f"Bearer {key.text}") for key in keys],
    )


def statuses(clients: list[httpx2.Client], *keys: Key) -> list[int]:
    with ThreadPoolExecutor() as threads:
        asked = [threads.submit(answer, client, *keys) for client in clients]
    return [each.result().status_code for each in asked]


def ask_until(stop: Event, client: httpx2.Client, key: Key) -> list[Answer]:
    answers: list[Answer] = []
    while not stop.is_set():
        asked_at = time.monotonic()
        answers.append(Answer(asked_at, answer(client, key).status_code))
    return answers


def test_a_key_is_shown_once_and_the_database_has_only_its_hash(
    database: Database,
    gateways: list[httpx2.Client],
) -> None:
    first = database.new_key("create", "payroll")
    second = database.new_key("create", "payroll")

    assert statuses(gateways, first) == [200, 200]
    assert statuses(gateways, second) == [200, 200]
    text, secret, digest = first.traces
    dump = database.dump()
    assert digest in dump
    assert text not in dump
    assert secret not in dump


def test_both_gateways_refuse_a_revoked_key_on_the_next_request(
    database: Database,
    gateways: list[httpx2.Client],
) -> None:
    key = database.new_key("create", "payroll")
    other = database.new_key("create", "payroll")
    assert statuses(gateways, key) == [200, 200]

    assert database.command("revoke", key.id).code == 0

    assert statuses(gateways, key) == [401, 401]
    assert statuses(gateways, other) == [200, 200]
    assert database.command("revoke", key.id).code == 0
    assert database.command("replace", key.id).code == 1
    for command, missing in (("revoke", "no key"), ("replace", "no active key")):
        refused = database.command(command, other.text)
        assert refused.code == 1
        assert f"there is {missing} with that id" in refused.err
        assert "The id is the 16 characters after llmp-" in refused.err
        assert other.text not in refused.err
    assert statuses(gateways, key) == [401, 401]


@pytest.mark.parametrize("command", ["revoke", "replace"])
def test_a_change_during_traffic_holds_for_each_request_after_it(
    database: Database,
    gateways: list[httpx2.Client],
    command: str,
) -> None:
    key = database.new_key("create", "payroll")
    stop = Event()
    with ThreadPoolExecutor() as threads:
        traffic = [
            threads.submit(ask_until, stop, client, key)
            for client in gateways
            for _ in range(4)
        ]
        try:
            time.sleep(1)
            if command == "replace":
                new = database.new_key("replace", key.id)
                changed_at = time.monotonic()
                assert statuses(gateways, new) == [200, 200]
            else:
                assert database.command("revoke", key.id).code == 0
                changed_at = time.monotonic()
            time.sleep(0.5)
        finally:
            stop.set()

    for caller in traffic:
        answers = caller.result()
        seen = [each.status for each in answers]
        assert set(seen) == {200, 401}
        assert seen == sorted(seen)
        assert {each.status for each in answers if each.asked_at > changed_at} == {401}


def test_a_key_from_before_the_role_still_works(
    database: Database,
    gateways: list[httpx2.Client],
) -> None:
    assert statuses(gateways, database.key_from_before_the_role) == [200, 200]


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE usage DROP COLUMN status",
        "DROP TABLE usage",
        "TRUNCATE usage",
        "DELETE FROM keys",
        "UPDATE release SET written_by = 1",
        "CREATE TABLE made_up ()",
        "CREATE ROLE made_up",
        "CREATE DATABASE made_up",
        "ALTER ROLE gateway SUPERUSER",
        "SET ROLE postgres",
        "SELECT rolpassword FROM pg_authid",
        "COPY (SELECT 1) TO PROGRAM 'true'",
    ],
)
def test_the_gateways_role_can_only_use_the_tables(
    database: Database,
    statement: str,
) -> None:
    async def ask() -> None:
        connection = await asyncpg.connect(database.url)
        try:
            await connection.execute("SELECT FROM usage")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(ask())


def test_only_one_of_several_replacements_at_once_makes_a_key(
    database: Database,
) -> None:
    key = database.new_key("create", "payroll")

    with ThreadPoolExecutor() as threads:
        running = [
            threads.submit(database.command, "replace", key.id) for _ in range(5)
        ]
    done = [each.result() for each in running]

    assert sorted(finished.code or 0 for finished in done) == [0, 1, 1, 1, 1]
    assert sum(len(finished.out.splitlines()) for finished in done) == 1


@pytest.mark.parametrize(
    "redirect",
    [
        "",
        ">&-",
        pytest.param(
            ">/dev/full",
            marks=pytest.mark.skipif(
                not Path("/dev/full").exists(),
                reason="needs /dev/full",
            ),
        ),
    ],
)
def test_a_new_key_that_cannot_be_written_changes_nothing(
    database: Database,
    gateways: list[httpx2.Client],
    redirect: str,
) -> None:
    key = database.new_key("create", "payroll")
    count = "SELECT count(*) FROM keys WHERE team = $1"
    before = database.query(count, "payroll")
    script = f"""import os, sys
reader, writer = os.pipe()
os.dup2(writer, 1)
os.close(reader)
os.execv("/bin/sh", ["sh", "-c", 'exec "$@" {redirect}', "sh", *sys.argv[1:]])
"""

    replaced = run(
        sys.executable,
        "-c",
        script,
        *(sys.executable, "-m", "local_llm_platform.keys", "replace", key.id),
        GATEWAY_DATABASE_URL=database.url,
    )

    message = "the new key cannot be written to standard output, so nothing is changed"
    assert replaced == Finished(1, "", f"keys: {message}\n")
    assert database.query(count, "payroll") == before
    assert statuses(gateways, key) == [200, 200]


def test_a_request_with_no_single_active_key_is_refused(
    database: Database,
    gateways: list[httpx2.Client],
) -> None:
    key = database.new_key("create", "payroll")
    first_differs = Key("", f"x{key.text[1:]}")
    last_differs = Key("", f"{key.text[:-1]}{'A' if key.text[-1] != 'A' else 'B'}")

    assert statuses(gateways, key) == [200, 200]
    assert statuses(gateways) == [401, 401]
    assert statuses(gateways, key, key) == [401, 401]
    assert statuses(gateways, first_differs) == [401, 401]
    assert statuses(gateways, last_differs) == [401, 401]
    assert statuses(gateways, Key("", f"{key.text} x")) == [401, 401]


def test_a_gateway_started_without_the_database_works_when_it_comes(
    database: Database,
    model_url: str,
    log_folder: Path,
) -> None:
    key = database.new_key("create", "payroll")
    database.tell("stop")
    try:
        with gateway(database, model_url, log_folder / "early.log") as early:
            assert early.get("/healthz").status_code == 200
            refused = answer(early, key)
            assert refused.status_code == 503
            assert error_code(refused) == "keys_unavailable"

            database.tell("start")
            database.wait_until_prepared()

            assert statuses([early], key) == [200]
    finally:
        database.tell("start")
        database.wait_until_prepared()


def test_a_database_that_can_only_be_read_gives_503(
    database: Database,
    model_url: str,
    log_folder: Path,
) -> None:
    key = database.new_key("create", "payroll")
    only_read = "&default_transaction_read_only=on&target_session_attrs=read-write"

    with gateway_process(
        f"{database.url}{only_read}",
        model_url,
        log_folder / "read-only.log",
    ) as running:
        refused = answer(running.client, key)

    assert (refused.status_code, error_code(refused)) == (503, "keys_unavailable")


@pytest.mark.parametrize(("down", "up"), [("stop", "start"), ("pause", "unpause")])
def test_no_new_request_gets_in_while_the_database_is_away(
    database: Database,
    gateways: list[httpx2.Client],
    down: str,
    up: str,
) -> None:
    key = database.new_key("create", "payroll")
    revoked = database.new_key("create", "payroll")
    assert database.command("revoke", revoked.id).code == 0
    assert statuses(gateways, key) == [200, 200]

    database.tell(down)
    try:
        for each in (key, revoked):
            asked_at = time.monotonic()
            assert statuses(gateways * 3, each) == [503] * 6
            assert time.monotonic() - asked_at < LONGEST_CHECK_SECONDS
        assert [client.get("/healthz").status_code for client in gateways] == [200, 200]
    finally:
        database.tell(up)
        database.wait_until_prepared()

    assert statuses(gateways, key) == [200, 200]
    assert statuses(gateways, revoked) == [401, 401]


def test_no_log_and_no_error_has_a_key_or_its_hash(
    database: Database,
    gateways: list[httpx2.Client],
    log_folder: Path,
) -> None:
    key = database.new_key("create", "payroll")
    unknown = Key("", f"{key.text}x")
    answers = [
        answer(gateways[0], key),
        answer(gateways[0], unknown),
        answer(gateways[0], key, key),
    ]
    database.tell("stop")
    try:
        answers.append(answer(gateways[0], key))
        failed = [
            database.command("replace", key.id),
            database.command("revoke", key.text),
        ]
    finally:
        database.tell("start")
        database.wait_until_prepared()
    failed.append(database.command("revoke", key.text))

    assert [each.status_code for each in answers] == [200, 401, 401, 503]
    assert [each.code for each in failed] == [1, 1, 1]
    assert "/v1/chat/completions" in (log_folder / "one.log").read_text()
    texts = [log.read_text() for log in log_folder.iterdir()]
    texts += [f"{each.headers} {each.text}" for each in answers]
    texts += [f"{each.out} {each.err}" for each in failed]
    texts.append(database.tell("logs"))
    traces = [trace for made in [*database.made_keys, unknown] for trace in made.traces]
    found = sum(trace in text for text in texts for trace in traces)
    assert found == 0
