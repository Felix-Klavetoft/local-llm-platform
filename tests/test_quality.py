import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from local_llm_platform.quality import approval
from local_llm_platform.quality.__main__ import main
from local_llm_platform.quality.grading import is_right
from tests import fake_candidate
from tests.test_gateway import serve

type RunTest = Callable[[str], tuple[object, dict[str, Any], str]]

QUESTIONS = approval.read_questions()
OTHERS = [question["id"] for question in QUESTIONS["others"]]
DEVELOPMENT = Path(__file__).parents[1] / "trials" / "model" / "questions.json"


@pytest.fixture(scope="module")
def model_url() -> Iterator[str]:
    with serve(fake_candidate.create_app()) as url:
        yield url


@pytest.fixture
def run_test(
    model_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> RunTest:
    def run(model: str) -> tuple[object, dict[str, Any], str]:
        report = tmp_path / "report.json"
        monkeypatch.setenv("QUALITY_MODEL_KEY", fake_candidate.KEY)
        arguments = [model_url, model, "7", str(report)]
        monkeypatch.setattr(sys, "argv", ["quality", *arguments])
        with pytest.raises(SystemExit) as stopped:
            main()
        return (
            int(stopped.value.code or 0),
            json.loads(report.read_text("utf-8")),
            capsys.readouterr().out,
        )

    return run


def test_the_50_questions_are_not_those_used_for_development() -> None:
    questions = QUESTIONS["must_be_right"] + QUESTIONS["others"]
    held_back = {question["prompt"] for question in questions}
    development = {
        question["prompt"] for question in json.loads(DEVELOPMENT.read_text("utf-8"))
    }

    assert len(held_back) == 50
    assert not held_back & development


def test_a_version_with_right_answers_is_approved_without_showing_the_key(
    run_test: RunTest,
) -> None:
    code, report, out = run_test("right")

    assert (code, report["result"], report["reasons"]) == (0, "approved", [])
    assert (report["model"], report["version"]) == ("right", "7")
    assert report["settings"] == {
        "temperature": 0,
        "max_completion_tokens": 512,
        "seconds_per_answer": 60,
    }
    assert len(report["answers"]) == 50
    assert out.startswith("approved: right, version 7\n")
    assert fake_candidate.KEY not in out + json.dumps(report)


def test_one_wrong_answer_that_must_be_right_refuses(run_test: RunTest) -> None:
    must_be_right = QUESTIONS["must_be_right"][-1]["id"]

    code, report, out = run_test(f"wrong {must_be_right}")

    assert (code, report["result"]) == (1, "refused")
    assert report["reasons"] == [
        f"{must_be_right} must be right, and the answer is wrong",
    ]
    assert report["reasons"][0] in out


def test_8_other_wrong_answers_are_allowed(run_test: RunTest) -> None:
    code, report, _ = run_test(" ".join(["wrong", *OTHERS[:8]]))

    assert (code, report["result"]) == (0, "approved")


def test_9_other_wrong_answers_refuse(run_test: RunTest) -> None:
    code, report, _ = run_test(" ".join(["wrong", *OTHERS[:9]]))

    assert (code, report["result"]) == (1, "refused")
    assert report["reasons"] == [
        "29 of the 38 other answers are right, and at least 30 have to be",
    ]


@pytest.mark.parametrize("grade", ["wrong", "empty", "unfinished"])
def test_a_version_without_right_answers_is_refused(
    run_test: RunTest,
    grade: str,
) -> None:
    code, report, _ = run_test(grade)

    assert (code, report["result"]) == (1, "refused")
    assert {answer["grade"] for answer in report["answers"]} == {grade}


@pytest.mark.parametrize(
    ("model", "problem"),
    [
        ("failing", "the model server answered with status 500"),
        ("unreadable", "the answer is not one text that ended with stop or length"),
        ("broken", "the answer is not one text that ended with stop or length"),
        ("slow", "it took more than 0.5 seconds"),
    ],
)
def test_a_question_without_an_answer_refuses_and_stops_the_test(
    run_test: RunTest,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    problem: str,
) -> None:
    monkeypatch.setattr(approval, "SECONDS_PER_ANSWER", 0.5)

    code, report, _ = run_test(model)

    first = QUESTIONS["must_be_right"][0]["id"]
    assert (code, report["result"], report["answers"]) == (1, "refused", [])
    assert report["reasons"] == [
        f"no answer to {first}, and the test stopped: {problem}",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a limit for files")
@pytest.mark.parametrize("model", ["right", "wrong"])
def test_a_report_that_cannot_be_saved_leaves_the_result_in_the_output(
    model_url: str,
    tmp_path: Path,
    model: str,
) -> None:
    report = tmp_path / "report.json"
    variables = {
        "QUALITY_MODEL_KEY": fake_candidate.KEY,
        "PYTHON": sys.executable,
        "MODULE": "local_llm_platform.quality",
        "URL": model_url,
        "MODEL": model,
        "REPORT": str(report),
    }
    done = subprocess.run(
        [
            "/bin/sh",
            "-c",
            'ulimit -f 0; exec "$PYTHON" -m "$MODULE" "$URL" "$MODEL" 7 "$REPORT"',
        ],
        env=os.environ | variables,
        capture_output=True,
        check=False,
        text=True,
    )

    result, right = ("approved", 12) if model == "right" else ("refused", 0)
    assert done.returncode == 3
    assert done.stdout.startswith(f"{result}: {model}, version 7\n")
    assert f"must be right: {right} of 12 right\n" in done.stdout
    assert "report: " not in done.stdout
    assert done.stderr == f"the report was not saved in {report}: File too large\n"


def test_an_answer_that_is_nested_too_deep_to_read_is_wrong() -> None:
    [question, *_] = [
        question
        for question in QUESTIONS["must_be_right"] + QUESTIONS["others"]
        if question["kind"] == "json"
    ]

    assert is_right(question, fake_candidate.right_answer(question))
    for depth in (1_000, 20_000, 200_000):
        assert not is_right(question, "[" * depth)
        assert not is_right(question, "[" * depth + "]" * depth)


def test_a_key_that_the_server_repeats_is_not_shown(run_test: RunTest) -> None:
    code, report, out = run_test("repeats-key")

    assert (code, report["result"]) == (1, "refused")
    assert report["answers"][0]["text"] == "Bearer [key]"
    assert fake_candidate.KEY not in out + json.dumps(report)


def test_a_chemical_symbol_in_other_letter_case_is_wrong() -> None:
    [question] = [q for q in QUESTIONS["others"] if q["id"] == "symbol-for-sodium"]

    assert is_right(question, "Answer: Na")
    assert not is_right(question, "Answer: NA")


def test_an_address_without_http_is_refused_before_a_report_is_made(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    report = tmp_path / "report.json"
    monkeypatch.setenv("QUALITY_MODEL_KEY", fake_candidate.KEY)
    arguments = ["127.0.0.1:8100", "right", "7", str(report)]
    monkeypatch.setattr(sys, "argv", ["quality", *arguments])

    with pytest.raises(SystemExit) as stopped:
        main()

    assert stopped.value.code == 2
    assert "such as http://127.0.0.1:8100" in capsys.readouterr().err
    assert not report.exists()


def test_an_earlier_report_is_never_overwritten(run_test: RunTest) -> None:
    run_test("right")

    code, report, _ = run_test("wrong")

    assert (code, report["result"]) == (2, "approved")
