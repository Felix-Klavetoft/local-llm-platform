#!/usr/bin/env python3
import argparse
import asyncio
import json
import math
import os
import secrets
import signal
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
lazy import fcntl

import httpx2

from local_llm_platform.gateway.errors import GatewayError
from local_llm_platform.gateway.model_server import whole_chat
from local_llm_platform.releases.versions import read_pinned_versions

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

CLUSTER = os.environ.get("CLUSTER_NAME", "local-llm-platform")
STATE = Path.home() / ".local/state/local-llm-platform/clusters"
KUBECTL = (
    "kubectl",
    f"--kubeconfig={STATE / CLUSTER}.kubeconfig",
    "--namespace=local-llm-platform",
)
KEYS = (
    "exec",
    "deployment/gateway",
    "--",
    "python",
    "-m",
    "local_llm_platform.keys",
)
GET_REQUESTS = ("get", "configmap", "release-requests")
REQUESTS_ONLY = r"--output=jsonpath={.data.requests\.json}"
MANY = "999999999"
USERS = 3
QUESTIONS = (
    "Name {} things that keep food cold.",
    "Write one sentence about rain number {}.",
    "Give tip number {} for packing a suitcase.",
    "Say in a few words what {} plus one is.",
)
LONGEST_CHAT_SECONDS = 130
TOTAL_SECONDS = (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30)
POLL_SECONDS = 2
SIGNAL_SECONDS = 0.1
LONGEST_WAIT_SECONDS = 120
NOT_REPLAYED = "The release was not replayed."
NO_RESULT = (
    "The replay has ended without the result of release {} of {}. If that release has "
    "started, or starts later, the release controller runs it to its end."
)
NOT_READABLE = "kubectl gave no readable answer."
NOT_TAKEN_BACK = (
    "The clean-up failed. Revoke the key {} and lower the limits of the team {} by "
    "hand. docs/reference.md says how, under Replay a release."
)
FIND_TAKEN = """
SELECT coalesce(
    json_object_agg(number, CASE WHEN result IS NULL THEN request ->> 'version' END),
    '{}'
) FROM release_requests
"""
FIND_CANDIDATE = "SELECT candidate_version FROM release"
FIND_REQUEST = """
SELECT request = '{}', request ->> 'version' FROM release_requests WHERE number = {}
"""
FIND_LIMITS = """
SELECT requests_per_minute, tokens_per_day, concurrent_requests
FROM teams WHERE name = '{}'
"""
SHOW = """
SELECT CASE
    WHEN result IS NULL THEN phase || ', with ' || candidate_share || '% of the chats'
    ELSE concat_ws(', ', result, reason, detail)
END, coalesce(result, '')
FROM release, release_requests WHERE number = {}
"""


class ReplayError(Exception):
    def __init__(self, cause: str, by_hand: str = "") -> None:
        super().__init__(cause)
        self.cause = cause
        self.by_hand = by_hand

    @property
    def first_cause(self) -> str:
        found = self.cause
        earlier = self.__context__
        while earlier:
            if isinstance(earlier, ReplayError):
                found = earlier.cause
            earlier = earlier.__context__
        return found


def output(
    *command: str,
    start_new_session: bool = False,
    by_hand: str = "",
    signals: Sequence[int] = (),
    deadline: float = math.inf,
) -> str:
    def is_over() -> bool:
        return bool(signals) or time.monotonic() >= deadline

    async def wait() -> tuple[int | None, bytes]:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=subprocess.PIPE,
            start_new_session=start_new_session,
        )
        answer = asyncio.create_task(process.communicate())
        while not answer.done() and not is_over():
            await asyncio.wait({answer}, timeout=SIGNAL_SECONDS)
        if sys.platform != "win32" and not answer.done():
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
        out, _ = await answer
        return process.returncode, out

    try:
        code, out = asyncio.run(wait())
    except OSError as error:
        cause = f"{command[0]} cannot be run: {error.strerror}."
        raise ReplayError(cause, by_hand) from None
    if is_over():
        return ""
    if code != 0:
        cause = f"{command[0]} ended with exit code {code}. Any error it gave is above."
        raise ReplayError(cause, by_hand)
    return out.decode().strip()


def in_cluster(
    *command: str,
    by_hand: str = "",
    signals: Sequence[int] = (),
    deadline: float = math.inf,
) -> str:
    return output(
        *KUBECTL,
        *command,
        start_new_session=True,
        by_hand=by_hand,
        signals=signals,
        deadline=deadline,
    )


def query(
    sql: str,
    signals: Sequence[int] = (),
    deadline: float = math.inf,
) -> str:
    psql = ("psql", "--username=postgres", "--no-psqlrc", "--tuples-only", "--no-align")
    command = ("exec", "postgres-0", "--", *psql, f"--command={sql}")
    return in_cluster(*command, signals=signals, deadline=deadline)


@contextmanager
def only_replay() -> Generator[None]:
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "replay.lock").open("w") as lock:
        if sys.platform != "win32":
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit(
                    "A replay is already running on this computer. "
                    "Start this one when it has ended.",
                )
        yield


def read_json(answer: str) -> dict[str, Any]:
    try:
        return json.loads(answer)
    except ValueError:
        raise ReplayError(NOT_READABLE) from None


def three_parts(answer: str, mark: str) -> tuple[str, str, str]:
    try:
        first, second, third = answer.split(mark, 2)
    except ValueError:
        raise ReplayError(NOT_READABLE) from None
    return first, second, third


def next_number() -> int:
    given = read_json(in_cluster(*GET_REQUESTS, REQUESTS_ONLY))
    taken = read_json(query(FIND_TAKEN))
    not_taken = {
        number: request["version"]
        for number, request in given.items()
        if number not in taken
    }
    running = {number: version for number, version in taken.items() if version}
    if not_ended := [*running.items(), *not_taken.items()]:
        number, version = not_ended[0]
        sys.exit(
            f"Release {number} of {version} has not ended. "
            "Start the replay again when it has.",
        )
    if candidate := query(FIND_CANDIDATE):
        sys.exit(
            f"{candidate} is a candidate that somebody set by hand, and no release "
            "starts while it is there. Take it away and start the replay again. "
            "docs/reference.md says how, under Two versions at once.",
        )
    return max(map(int, taken), default=0) + 1


def write_request(version: str, total_seconds: float) -> str:
    few = {"most_percent": 5, "most_above_others_percent": 5}
    request = {
        "version": version,
        "failed": {"most_percent": 2, "most_above_others_percent": 2},
        "first_text": {"after_seconds": 1} | few,
        "total": {"after_seconds": total_seconds} | few,
        "chats_per_step": 100,
        "step_seconds": 30,
        "last_step_seconds": 60,
        "longest_step_seconds": 600,
        "start_seconds": 180,
        "missing_seconds": 60,
    }
    return json.dumps(request)


async def is_whole(answer: httpx2.Response) -> bool:
    try:
        chunks = [event.chunk async for event in whole_chat(answer)]
    except GatewayError:
        return False
    return all(chunk.error is None for chunk in chunks)


def chat(client: httpx2.Client, model: str, number: int) -> str:
    question = QUESTIONS[number % len(QUESTIONS)].format(number)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": question}],
        "stream": True,
        "temperature": 0,
        "max_tokens": 20,
    }
    try:
        answer = client.post("/v1/chat/completions", json=body)
    except httpx2.HTTPError:
        return "failed"
    return "whole" if asyncio.run(is_whole(answer)) else "failed"


def set_limits(
    team: str,
    limits: tuple[str, str, str],
    by_hand: str = "",
) -> None:
    requests, tokens, chats = limits
    per_time = ("--requests-per-minute", requests, "--tokens-per-day", tokens)
    chats_at_once = ("--concurrent-requests", chats)
    in_cluster(*KEYS, "limit", team, *per_time, *chats_at_once, by_hand=by_hand)


@contextmanager
def temporary_key() -> Generator[str]:
    team = f"replay-{secrets.token_hex(4)}"
    key = in_cluster(*KEYS, "create", team)
    _, key_id, _ = three_parts(key, "-")
    by_hand = NOT_TAKEN_BACK.format(key_id, team)
    try:
        limits = three_parts(query(FIND_LIMITS.format(team)), "|")
        try:
            set_limits(team, (MANY, MANY, str(USERS)))
            yield key
        finally:
            set_limits(team, limits, by_hand)
    finally:
        in_cluster(*KEYS, "revoke", key_id, by_hand=by_hand)


@contextmanager
def traffic(url: str, key: str) -> Generator[Counter[str]]:
    answers: Counter[str] = Counter()
    is_over = False

    def ask_again_and_again(model: str, number: int) -> None:
        while not is_over:
            result = chat(client, model, number)
            answers[result] += 1
            number += USERS
            if result == "failed":
                time.sleep(1)

    with (
        httpx2.Client(
            base_url=url,
            headers={"Authorization": f"Bearer {key}"},
            timeout=LONGEST_CHAT_SECONDS,
            trust_env=False,
        ) as client,
        ThreadPoolExecutor(USERS) as threads,
    ):
        try:
            answer = client.get("/v1/models").raise_for_status()
        except httpx2.HTTPError as error:
            problem = str(error).partition("\n")[0] or type(error).__name__
            cause = f"The gateway at {url} did not list its models: {problem}."
            raise ReplayError(cause) from None
        [model] = answer.json()["data"]
        for each in range(USERS):
            threads.submit(ask_again_and_again, model["id"], each)
        try:
            yield answers
        finally:
            is_over = True


def collect_signals() -> list[int]:
    signals: list[int] = []
    if sys.platform != "win32":
        for each in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(each, lambda number, _: signals.append(number))
    return signals


def wait_until_taken(number: int, request: str, signals: list[int]) -> bool:
    deadline = time.monotonic() + LONGEST_WAIT_SECONDS
    while not signals:
        found = query(FIND_REQUEST.format(request, number), signals, deadline)
        if signals:
            break
        is_same, _, version = found.partition("|")
        if is_same == "f":
            sys.exit(
                f"Another request, for {version}, came first and took the number "
                f"{number}, so yours never starts. Start the replay again when "
                f"release {number} has ended.",
            )
        seconds_left = deadline - time.monotonic()
        if seconds_left <= 0:
            sys.exit(
                f"The replay did not see release {number} start within "
                f"{LONGEST_WAIT_SECONDS} seconds, so no questions were asked. "
                "The release controller may have started it, or may still do so.",
            )
        if is_same == "t":
            return True
        time.sleep(min(POLL_SECONDS, seconds_left))
    return False


def watch(number: int, version: str, signals: list[int]) -> str:
    began = time.monotonic()
    shown = ""
    while not signals:
        text, _, result = query(SHOW.format(number), signals).rpartition("|")
        if signals:
            break
        if text not in {"", shown}:
            seconds = time.monotonic() - began
            sys.stdout.write(f"{seconds:4.0f} s  {version}: {text}\n")
            sys.stdout.flush()
            shown = text
        if result:
            return result
        time.sleep(POLL_SECONDS)
    return "interrupted"


def run(arguments: argparse.Namespace) -> None:
    version = arguments.version
    signals: list[int] = []
    answers: Counter[str] = Counter()
    result = "interrupted"
    still_runs = NOT_REPLAYED
    try:
        number = next_number()
        request = write_request(version, arguments.total_seconds)
        submit = f"--set-json=controller.requests.{number}={request}"
        still_runs = NO_RESULT.format(number, version)
        started = output("scripts/cluster.sh", "start", *arguments.options, submit)
        url = started.rpartition("ready on ")[2]
        signals = collect_signals()
        if wait_until_taken(number, request, signals):
            with temporary_key() as key, traffic(url, key) as answers:
                result = watch(number, version, signals)
                if result != "interrupted":
                    still_runs = ""
    except ReplayError as error:
        sys.exit(" ".join(filter(None, (error.first_cause, error.by_hand, still_runs))))
    sys.stdout.write(
        f"The users got {answers['whole']} whole answers and {answers['failed']} "
        "errors.\n",
    )
    sys.exit(128 + signals[0] if signals else result != "released")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Release a pinned version in the local cluster while three users "
        "ask it the same questions in the same order each time.",
    )
    parser.add_argument(
        "--total-seconds",
        type=float,
        choices=TOTAL_SECONDS,
        default=5,
        help="stop the release when over 5%% of the answers take longer than this",
    )
    parser.add_argument(
        "version",
        choices=read_pinned_versions().versions,
        help="a name in versions.json",
    )
    parser.add_argument(
        "options",
        nargs=argparse.REMAINDER,
        help="the options that you gave to scripts/cluster.sh start",
    )
    arguments = parser.parse_args()
    with only_replay():
        run(arguments)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(128 + signal.SIGINT)
