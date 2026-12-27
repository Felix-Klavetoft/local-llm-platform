import asyncio
import socket
import sys
from collections.abc import Callable

import pytest

from local_llm_platform.keys.__main__ import main
from local_llm_platform.keys.store import DatabaseDownError, TeamStore

type RunKeys = Callable[..., tuple[object, str, str]]

LOGIN = "postgres:made-up-password"


@pytest.fixture
def closed_database() -> str:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    return f"postgresql://{LOGIN}@127.0.0.1:{port}/postgres"


@pytest.fixture
def run_keys(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> RunKeys:
    def run(database_url: str, *arguments: str) -> tuple[object, str, str]:
        monkeypatch.setenv("GATEWAY_DATABASE_URL", database_url)
        monkeypatch.setattr(sys, "argv", ["keys", *arguments])
        with pytest.raises(SystemExit) as stopped:
            main()
        printed = capsys.readouterr()
        return stopped.value.code, printed.out, printed.err

    return run


def test_no_key_is_active_when_the_database_does_not_answer(
    closed_database: str,
) -> None:
    async def look_up() -> None:
        keys = TeamStore(closed_database)
        async with keys.connect():
            await keys.find_caller("any-key")

    with pytest.raises(DatabaseDownError, match=r"^\w+$"):
        asyncio.run(look_up())


def test_a_command_without_a_database_shows_no_key(
    run_keys: RunKeys,
    closed_database: str,
) -> None:
    message, out, _ = run_keys(closed_database, "create", "payroll")

    assert out == ""
    assert "the database did not confirm the change" in str(message)
    assert LOGIN not in str(message)


@pytest.mark.parametrize(
    "database_url",
    [
        "",
        f"mysql://{LOGIN}@127.0.0.1/postgres",
        f"postgresql://{LOGIN}@/postgres",
        f"postgresql://{LOGIN}@127.0.0.1:port/postgres",
    ],
)
def test_an_address_that_cannot_be_used_is_refused_without_the_password(
    run_keys: RunKeys,
    database_url: str,
) -> None:
    message, out, _ = run_keys(database_url, "create", "payroll")

    assert out == ""
    assert "Set GATEWAY_DATABASE_URL" in str(message)
    assert LOGIN not in str(message)


@pytest.mark.parametrize("team", ["", "Payroll", "pay roll", "-payroll", "p" * 64, "å"])
def test_a_team_name_outside_the_rule_is_refused(
    run_keys: RunKeys,
    closed_database: str,
    team: str,
) -> None:
    code, _, err = run_keys(closed_database, "create", "--", team)

    assert code == 2
    assert "a team name has 1 to 63 lowercase letters" in err
