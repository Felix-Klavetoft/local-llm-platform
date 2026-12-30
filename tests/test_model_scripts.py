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
    programs.mkdir(parents=True)
    for name, text in FAKE_PROGRAMS.items():
        (programs / name).write_text(f"#!/bin/sh\n{text}\n")
        (programs / name).chmod(0o755)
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
