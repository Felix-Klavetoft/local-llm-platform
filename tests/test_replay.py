import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from subprocess import CompletedProcess
from threading import Thread

import pytest

from scripts import replay

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs on macOS")

REPLAY = Path(__file__).parents[1] / "scripts" / "replay.py"
FAKE_KUBECTL = """#!/bin/sh
echo "$*" >>calls
case "$*" in
*"keys create"*) echo llmp-made0up-secret ;;
*configmap*) echo "$GIVEN" ;;
*json_object_agg*) echo "$TAKEN" ;;
*"FROM teams"*) echo "60|100000|3" ;;
*"FROM release"*)
    kill -s "$SIGNAL" -- "-$PPID"
    sleep 1
    echo "shifting, with 10% of the chats|"
    ;;
esac
"""


class FakeGateway(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.answer(b'{"data": [{"id": "made-up"}]}')

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.answer(b"data: [DONE]\n\n")

    def answer(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run_replay(folder: Path, port: int, **variables: str) -> CompletedProcess[str]:
    start = f"#!/bin/sh\necho start >>calls\necho ready on http://127.0.0.1:{port}\n"
    for file, script in (("scripts/cluster.sh", start), ("kubectl", FAKE_KUBECTL)):
        path = folder / file
        path.parent.mkdir(exist_ok=True)
        path.write_text(script)
        path.chmod(0o755)
    (folder / "scripts" / "replay.py").symlink_to(REPLAY)
    path = f"{folder}{os.pathsep}{os.environ['PATH']}"
    return subprocess.run(
        [sys.executable, "scripts/replay.py", "qwen3-4b-2507-4bit-dwq-1"],
        cwd=folder,
        env=os.environ | {"HOME": str(folder), "PATH": path, "GIVEN": "{}"} | variables,
        capture_output=True,
        check=False,
        start_new_session=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(("name", "code"), [("HUP", 129), ("INT", 130), ("TERM", 143)])
def test_a_replay_that_is_stopped_takes_its_key_and_limits_back(
    tmp_path: Path,
    name: str,
    code: int,
) -> None:
    with ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        taken = '{"6": null}'
        stopped = run_replay(tmp_path, server.server_port, SIGNAL=name, TAKEN=taken)
        server.shutdown()

    assert (stopped.returncode, stopped.stderr) == (code, "")
    assert "The users got " in stopped.stdout
    limits, revoked = (tmp_path / "calls").read_text().splitlines()[-2:]
    assert limits.endswith(
        " --requests-per-minute 60 --tokens-per-day 100000 --concurrent-requests 3",
    )
    assert revoked.endswith("revoke made0up")


@pytest.mark.parametrize("taken", ['{"6": "made-up-2"}', '{"5": null}'])
def test_a_replay_stops_before_it_changes_anything_when_a_release_has_not_ended(
    tmp_path: Path,
    taken: str,
) -> None:
    given = '{"6": {"version": "made-up-2"}}'
    refused = run_replay(tmp_path, 0, GIVEN=given, TAKEN=taken)

    assert (refused.returncode, refused.stdout) == (1, "")
    assert refused.stderr == (
        "Release 6 of made-up-2 has not ended. Start the replay again when it has.\n"
    )
    calls = (tmp_path / "calls").read_text()
    assert "SELECT" in calls
    assert "start\n" not in calls
    assert "local_llm_platform.keys" not in calls


def test_a_replay_stops_before_it_does_anything_when_another_one_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / ".local/state/local-llm-platform/clusters"
    monkeypatch.setattr(replay, "STATE", state)

    with replay.only_replay():
        refused = run_replay(tmp_path, 0, TAKEN="{}")

    assert (refused.returncode, refused.stdout) == (1, "")
    assert refused.stderr == (
        "A replay is already running on this computer. "
        "Start this one when it has ended.\n"
    )
    assert not (tmp_path / "calls").exists()


def test_a_replay_of_a_version_that_git_does_not_pin_never_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    started: list[object] = []
    monkeypatch.setattr(replay, "STATE", tmp_path)
    monkeypatch.setattr(replay, "run", started.append)
    monkeypatch.setattr(sys, "argv", ["replay.py", "made-up"])

    with pytest.raises(SystemExit) as stopped:
        replay.main()

    assert (stopped.value.code, started) == (2, [])
    refusal = capsys.readouterr().err
    assert "argument version: invalid choice: 'made-up'" in refusal
    assert "qwen3-4b-2507-4bit-dwq-1" in refusal


def test_two_replays_at_once_leave_no_raised_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limits: dict[str, str] = {}

    def in_cluster(*command: str, **_: str) -> str:
        match command[6:]:
            case ("create", team):
                limits.setdefault(team, "60|100000|3")
            case ("limit", team, _, requests, _, tokens, _, chats):
                limits[team] = f"{requests}|{tokens}|{chats}"
            case ("revoke", _):
                pass
            case _:
                [asked] = [team for team in limits if f"'{team}'" in command[-1]]
                return limits[asked]
        return "llmp-made0up-secret"

    monkeypatch.setattr(replay, "in_cluster", in_cluster)
    first, second = replay.temporary_key(), replay.temporary_key()
    with first:
        second.__enter__()
    raised = sorted(limits.values())
    second.__exit__(None, None, None)

    assert raised == ["60|100000|3", "999999999|999999999|3"]
    assert set(limits.values()) == {"60|100000|3"}
