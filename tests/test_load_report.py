import json
import runpy
import sys
lazy from pathlib import Path

import pytest

from load.report import QUESTIONS, main


def speed(clients: int, tokens_per_second: float) -> dict[str, object]:
    return {
        "clients": clients,
        "requests": 2,
        "input_tokens": 512,
        "tokens_per_second": tokens_per_second,
        "first_token_ms": [100, 200],
        "next_token_ms": [10, 20],
    }


def save_round(folder: Path, number: int, tokens_per_second: float) -> None:
    questions = json.loads(QUESTIONS.read_text("utf-8"))
    made_up = {
        "commit": "made-up",
        "started": f"2026-12-26T20:0{number}:00Z",
        "hardware": "made-up Mac",
        "versions": "vllm 0",
        "model": "made-up-model",
        "flags": f"--max-num-seqs=4 --kv-cache-memory-bytes={1024**3}",
        "start_seconds": 10,
        "cold": speed(1, 1),
        "warm": [speed(clients, tokens_per_second) for clients in (1, 4, 8)],
        "long_prompt": speed(1, 1),
        "preemptions": 0,
        "before": "AC Power",
        "after": "AC Power",
        "gpu_percent_at_4_clients": [99],
        "peak_bytes": [1024**3, 3 * 1024**3],
        "replies": [
            {"id": question["id"], "text": "no idea", "finish_reason": "stop"}
            for question in questions
        ],
    }
    path = folder / f"round-{number}" / "baseline.json"
    path.parent.mkdir()
    path.write_text(json.dumps(made_up), "utf-8")


def test_the_report_shows_the_median_and_the_range_of_the_rounds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for number, tokens_per_second in enumerate((90.0, 70.5, 80.0), 1):
        save_round(tmp_path, number, tokens_per_second)
    main(tmp_path)
    rows = [
        line.split(" | ")[1:]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("| baseline |")
    ]
    assert rows[0][:3] == ["80 (70.5 to 90)"] * 3
    assert rows[1][:3] == ["0", "4", "5"]


def test_the_report_shows_the_cache_runs_alone_with_their_commit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = {
        "commit": "made-up-cache",
        "flags": "--max-num-seqs=4",
        "cache_bytes": 1024**3,
        "wired_growth_bytes": 3 * 1024**3,
        "largest_footprint_bytes": 2 * 1024**3,
    }
    (tmp_path / "cache.jsonl").write_text(json.dumps(run), "utf-8")
    main(tmp_path)
    shown = capsys.readouterr().out
    assert "cache runs on commit made-up-cache" in shown
    assert "| 4 requests, 1024 MiB cache | 3 | 2 |" in shown


def test_the_report_keeps_the_number_of_the_round(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_round(tmp_path, 3, 80.0)
    main(tmp_path)
    assert "| 3 | baseline | AC Power | AC Power |" in capsys.readouterr().out


def test_the_report_never_adds_a_round_with_the_fake_model_to_real_ones(
    tmp_path: Path,
) -> None:
    save_round(tmp_path, 1, 80.0)
    real = json.loads((tmp_path / "round-1" / "baseline.json").read_text("utf-8"))
    fake = real | {"is_fake": True, "limits": "made-up", "steps": []}
    (tmp_path / "round-1" / "gateway.json").write_text(json.dumps(fake), "utf-8")

    with pytest.raises(SystemExit, match="the fake model beside real ones"):
        main(tmp_path)


@pytest.mark.parametrize("name", ["round-2/baseline.json", "cache.jsonl"])
def test_the_report_names_a_measurement_that_is_cut_off(
    tmp_path: Path,
    name: str,
) -> None:
    save_round(tmp_path, 1, 80.0)
    cut_off = tmp_path / name
    cut_off.parent.mkdir(exist_ok=True)
    cut_off.write_text('{"commit": "made-', "utf-8")

    with pytest.raises(SystemExit) as stopped:
        main(tmp_path)

    place = f"line 1 of {cut_off}" if name == "cache.jsonl" else str(cut_off)
    assert str(stopped.value).startswith(f"{place} is not a measurement")
    assert "Remove it and measure again" in str(stopped.value)


def test_the_report_without_a_folder_says_how_to_run_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["report"])
    monkeypatch.delitem(sys.modules, "load.report")

    with pytest.raises(SystemExit) as stopped:
        runpy.run_module("load.report", run_name="__main__")

    assert stopped.value.code == "usage: python -m load.report <folder>"
