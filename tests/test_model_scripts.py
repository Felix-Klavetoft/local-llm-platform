import os
import shutil
import sys
from pathlib import Path

import pytest

from integration.parts import run
from local_llm_platform.model_side import vllm
from local_llm_platform.releases.versions import read_pinned_versions

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs on macOS")

ROOT = Path(__file__).parents[1]
REASON = "the made-up reason why the server died"
FAKE_VLLM = f"""[ "$1" = serve ] || exit 1
echo "MLX device set to: Device(gpu, 0)"
echo "{REASON}"
touch started
exec /bin/sleep 20"""
FAKE_PROGRAMS = {
    "caffeinate": "",
    "curl": 'case "$*" in *health*) [ -e started ] ;; *) exit 52 ;; esac',
    "footprint": "",
    "git": "echo made-up",
    "hf": "echo .",
    "ioreg": """echo '"Device Utilization %"=0'""",
    "memory_pressure": "",
    "pmset": """echo "Now drawing from 'AC Power'\"""",
    "python": "echo 1",
    "sleep": "exec /bin/sleep 0.05",
    "sw_vers": "",
    "sysctl": 'case "$*" in *pressure*) echo 1 ;; *) echo 1073741824 ;; esac',
    "uv": "echo made-up",
    "vllm": FAKE_VLLM,
    "vm_stat": "echo Swapouts: 0.",
}
OTHER_RUN = "made-up measurements of another run"
FAKE_PROGRAMS_OF_THE_GATEWAY_RUN = {
    "curl": "",
    "docker": "",
    "git": "echo made-up",
    "jq": "echo 1",
    "k6": f'echo "{OTHER_RUN}" >"$HOME/results/round-1/gateway.json"',
    "python": """case "$*" in *uvicorn*) exec /bin/sleep 20 ;; *) echo 1 ;; esac""",
    "uv": "",
}


def write_programs(folder: Path, programs: dict[str, str]) -> None:
    folder.mkdir(parents=True)
    for name, text in programs.items():
        (folder / name).write_text(f"#!/bin/sh\n{text}\n")
        (folder / name).chmod(0o755)


@pytest.mark.parametrize(
    ("script", "arguments"),
    [
        ("load/model.sh", ["1", "results", "baseline"]),
        ("trials/model/run.sh", ["results"]),
        ("trials/vllm/run.sh", []),
    ],
)
def test_the_log_of_a_model_server_that_dies_comes_in_the_terminal(
    tmp_path: Path,
    script: str,
    arguments: list[str],
) -> None:
    for folder in ("load", "trials", "src/local_llm_platform/releases"):
        ignored = shutil.ignore_patterns(".venv", "results", "__pycache__")
        shutil.copytree(ROOT / folder, tmp_path / folder, ignore=ignored)
    programs = tmp_path / "trials" / "vllm" / ".venv" / "bin"
    write_programs(programs, FAKE_PROGRAMS)
    pinned = read_pinned_versions()
    vllm.model_folder(tmp_path, pinned.versions[pinned.first]).mkdir(parents=True)

    stopped = run(
        str(tmp_path / script),
        *(str(tmp_path / each) if each == "results" else each for each in arguments),
        HOME=str(tmp_path),
        PATH=f"{programs}{os.pathsep}{os.environ['PATH']}",
    )

    assert stopped.code != 0
    assert REASON in stopped.err


def test_a_gateway_run_leaves_the_measurements_that_another_run_saved_meanwhile(
    tmp_path: Path,
) -> None:
    (tmp_path / "load").mkdir()
    shutil.copy(ROOT / "load" / "gateway.sh", tmp_path / "load")
    programs = tmp_path / ".venv" / "bin"
    write_programs(programs, FAKE_PROGRAMS_OF_THE_GATEWAY_RUN)

    stopped = run(
        str(tmp_path / "load" / "gateway.sh"),
        "--fake",
        "1",
        str(tmp_path / "results"),
        HOME=str(tmp_path),
        PATH=f"{programs}{os.pathsep}{os.environ['PATH']}",
    )

    saved = tmp_path / "results" / "round-1" / "gateway.json"
    assert saved.read_text() == f"{OTHER_RUN}\n"
    assert stopped.code == 1
    assert "gateway.json: cannot overwrite existing file" in stopped.err
    assert f"FAIL this round was not saved in {saved}" in stopped.err
