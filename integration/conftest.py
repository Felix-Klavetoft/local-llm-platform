lazy from collections.abc import Iterator
lazy from contextlib import AbstractContextManager
lazy from pathlib import Path

import httpx2
import pytest

from integration.parts import (
    UNLIMITED,
    Database,
    DatabaseWithClock,
    Launch,
    gateway,
    gateway_process,
)
from tests import fake_model
from tests.test_gateway import serve
lazy from integration.parts import Gateway


@pytest.fixture(scope="session")
def database() -> Iterator[Database]:
    database = Database()
    try:
        database.create()
        database.wait_until_prepared(with_role=False)
        made = database.command_as_owner("create", "early")
        database.key_from_before_the_role = database.keep_key(made)
        database.wait_until_prepared()
        database.new_team("payroll")
        database.limit_platform(UNLIMITED, UNLIMITED)
        yield database
    finally:
        database.remove()


@pytest.fixture(scope="session")
def database_with_clock(database: Database) -> DatabaseWithClock:
    database_with_clock = DatabaseWithClock(database)
    database_with_clock.limit_platform(UNLIMITED, UNLIMITED)
    return database_with_clock


@pytest.fixture(scope="session")
def model_url() -> Iterator[str]:
    with serve(fake_model.create_app()) as url:
        yield url


@pytest.fixture
def model(model_url: str) -> Iterator[httpx2.Client]:
    with httpx2.Client(base_url=model_url, trust_env=False) as client:
        client.delete("/calls")
        yield client
        client.post("/release")


@pytest.fixture(scope="session")
def log_folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("logs")


@pytest.fixture(scope="session")
def gateways(
    database: Database,
    model_url: str,
    log_folder: Path,
) -> Iterator[list[httpx2.Client]]:
    with (
        gateway(database, model_url, log_folder / "one.log") as one,
        gateway(database, model_url, log_folder / "two.log") as two,
    ):
        yield [one, two]


def launcher(database: Database, model_url: str, log_folder: Path) -> Launch:
    def start(name: str) -> AbstractContextManager[Gateway]:
        return gateway_process(database.url, model_url, log_folder / f"{name}.log")

    return start


@pytest.fixture(scope="session")
def launch(database: Database, model_url: str, log_folder: Path) -> Launch:
    return launcher(database, model_url, log_folder)


@pytest.fixture(scope="session")
def launch_with_clock(
    database_with_clock: DatabaseWithClock,
    model_url: str,
    log_folder: Path,
) -> Launch:
    return launcher(database_with_clock, model_url, log_folder)


@pytest.fixture(scope="session")
def gateway_with_clock(launch_with_clock: Launch) -> Iterator[httpx2.Client]:
    with launch_with_clock("clock") as running:
        yield running.client
