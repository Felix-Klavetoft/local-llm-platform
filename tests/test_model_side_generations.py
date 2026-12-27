import os
import time
from typing import TYPE_CHECKING

import pytest

from local_llm_platform.model_side import generations
from local_llm_platform.model_side.generations import Generations, State

if TYPE_CHECKING:
    from pathlib import Path


def relay_on(refused_folder: Path) -> Generations:
    return Generations(refused_folder)


def test_a_relay_refuses_what_an_older_one_refuses_after_it_started(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(generations, "REMEMBERED", 1)
    older, newer = relay_on(tmp_path), relay_on(tmp_path)
    for generation in ("late", "another", "a-third"):
        assert older.ask(generation) is State.UNKNOWN
    assert not older.start("late")
    assert not newer.start("late")


def test_an_id_that_nobody_has_asked_for_in_a_day_is_not_kept(tmp_path: Path) -> None:
    relay = relay_on(tmp_path)
    for generation in ("old", "recent"):
        relay.ask(generation)
    [old] = [file for file in tmp_path.iterdir() if file.name == b"old".hex()]
    two_days_ago = time.time() - 2 * 24 * 60 * 60
    os.utime(old, (two_days_ago, two_days_ago))

    relay.ask("new")

    assert {file.name for file in tmp_path.iterdir()} == {b"recent".hex(), b"new".hex()}
    assert not relay_on(tmp_path).start("recent")


def test_a_saved_id_gets_unknown_when_old_ones_cannot_be_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(_: Path) -> None:
        raise PermissionError

    monkeypatch.setattr("pathlib.Path.iterdir", refuse)

    assert relay_on(tmp_path).ask("late") is State.UNKNOWN

    assert "old refused ids were not removed" in caplog.text
    assert not relay_on(tmp_path).start("late")


def test_an_id_that_cannot_be_saved_does_not_get_unknown(tmp_path: Path) -> None:
    (tmp_path / "file").touch()
    with pytest.raises(OSError, match="file"):
        relay_on(tmp_path / "file" / "refused").ask("late")
