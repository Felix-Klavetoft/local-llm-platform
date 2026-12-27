import logging
import re
import time
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

GENERATION = re.compile(rb"[A-Za-z0-9-]{1,64}")
REMEMBERED = 100_000
REFUSED_SECONDS = 24 * 60 * 60

logger = logging.getLogger("model side")


class State(StrEnum):
    RUNNING = "running"
    ENDED = "ended"
    UNKNOWN = "unknown"


def _is_refusal(name: str) -> bool:
    try:
        generation = bytes.fromhex(name)
    except ValueError:
        return False
    return generation.hex() == name and bool(GENERATION.fullmatch(generation))


class Generations:
    def __init__(self, refused_folder: Path) -> None:
        self._refused_folder = refused_folder
        self._states: dict[str, State] = {}

    def ask(self, generation: str) -> State:
        if generation in self._states:
            return self._states[generation]
        self._refused_folder.mkdir(parents=True, exist_ok=True)
        self._refused_file(generation).touch()
        try:
            self._forget_old_refusals()
        except OSError as error:
            logger.warning("old refused ids were not removed: %s", error)
        return State.UNKNOWN

    def start(self, generation: str) -> bool:
        if generation in self._states or self._is_refused(generation):
            return False
        self._remember(generation, State.RUNNING)
        return True

    def end(self, generation: str) -> None:
        self._states[generation] = State.ENDED

    def _refused_file(self, generation: str) -> Path:
        return self._refused_folder / generation.encode().hex()

    def _forget_old_refusals(self) -> None:
        oldest = time.time() - REFUSED_SECONDS
        for file in self._refused_folder.iterdir():
            if _is_refusal(file.name) and file.stat().st_mtime < oldest:
                file.unlink()

    def _is_refused(self, generation: str) -> bool:
        try:
            self._refused_file(generation).stat()
        except FileNotFoundError:
            return False
        return True

    def _remember(self, generation: str, state: State) -> None:
        self._states[generation] = state
        if len(self._states) > REMEMBERED:
            del self._states[
                next(g for g, s in self._states.items() if s is not State.RUNNING)
            ]
