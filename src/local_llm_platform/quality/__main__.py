import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TextIO

import httpx2
from pydantic import BaseModel, HttpUrl, TypeAdapter, ValidationError

from local_llm_platform.quality.approval import (
    SECONDS_PER_ANSWER,
    SETTINGS,
    Answer,
    Grade,
    judge,
    read_questions,
)

KEY = re.compile(r"[!-~]+")
SHOWN_CHARACTERS = 80
NOT_SAVED = 3


class Report(BaseModel):
    result: Literal["approved", "refused"]
    reasons: list[str]
    model: str
    version: str
    commit: str | None
    started: datetime
    seconds: float
    settings: dict[str, int]
    others_right_at_least: int
    answers: list[Answer]


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m local_llm_platform.quality",
        description="Ask a model version the 50 held-back questions and say if it is "
        "approved. The model server's key is read from QUALITY_MODEL_KEY.",
        epilog="Exit code 0: approved. 1: refused. 2: the test did not start. "
        "3: the test ended, but the report was not saved.",
    )
    parser.add_argument("url", type=_address, help="the model server's address")
    parser.add_argument("model", help="the model's name in each request")
    parser.add_argument(
        "version",
        help="what tells this version from others, such as the revision. "
        "It is written in the report and not checked",
    )
    parser.add_argument("report", type=Path, help="a new JSON file for the report")
    arguments = parser.parse_args()
    key = os.environ.get("QUALITY_MODEL_KEY", "")
    if not KEY.fullmatch(key):
        parser.error("set QUALITY_MODEL_KEY to the model server's key, without spaces")
    try:
        file = arguments.report.open("x", encoding="utf-8")
    except OSError as error:
        parser.error(f"cannot make the report: {error}")
    report = asyncio.run(
        _test(arguments.url, key, arguments.model, arguments.version),
    )
    problem = _save(report, file)
    sys.stdout.write(_summary(report))
    if problem:
        sys.stderr.write(f"the report was not saved in {arguments.report}: {problem}\n")
        sys.exit(NOT_SAVED)
    sys.stdout.write(f"report: {arguments.report}\n")
    sys.exit(report.result != "approved")


def _save(report: Report, file: TextIO) -> str | None:
    try:
        with file:
            file.write(report.model_dump_json(indent=2) + "\n")
    except OSError as error:
        return error.strerror or repr(error)
    return None


def _address(text: str) -> str:
    try:
        return str(TypeAdapter(HttpUrl).validate_python(text))
    except ValidationError:
        message = "write the whole address, such as http://127.0.0.1:8100"
        raise argparse.ArgumentTypeError(message) from None


async def _test(url: str, key: str, model: str, version: str) -> Report:
    commit = await _commit()
    started = datetime.now(UTC)
    clock = time.monotonic()
    async with httpx2.AsyncClient(
        base_url=url,
        headers={"Authorization": f"Bearer {key}"},
        timeout=None,
        trust_env=False,
    ) as client:
        verdict = await judge(client, model)
    return Report(
        result=verdict.result,
        reasons=verdict.reasons,
        model=model,
        version=version,
        commit=commit,
        started=started,
        seconds=round(time.monotonic() - clock, 1),
        settings={**SETTINGS, "seconds_per_answer": SECONDS_PER_ANSWER},
        others_right_at_least=read_questions()["others_right_at_least"],
        answers=[
            answer.model_copy(update={"text": answer.text.replace(key, "[key]")})
            for answer in verdict.answers
        ],
    )


async def _commit() -> str | None:
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            "describe",
            "--always",
            "--abbrev=40",
            "--exclude=*",
            "--dirty",
            cwd=Path(__file__).parent,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return None
    output, _ = await process.communicate()
    return output.decode().strip() or None


def _summary(report: Report) -> str:
    settings = ", ".join(f"{name} {value}" for name, value in report.settings.items())
    started = report.started.strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"{report.result}: {report.model}, version {report.version}",
        *(f"  reason: {reason}" for reason in report.reasons),
        f"commit {report.commit or 'unknown'}",
        f"started {started} UTC, took {report.seconds} seconds",
        f"settings: {settings}",
    ]
    for must_be_right, name in ((True, "must be right"), (False, "others")):
        grades = [
            answer.grade
            for answer in report.answers
            if answer.must_be_right == must_be_right
        ]
        lines.append(f"{name}: {grades.count(Grade.RIGHT)} of {len(grades)} right")
    lines += [
        f"  {answer.question} is {answer.grade}: {_end(answer.text)}"
        for answer in report.answers
        if answer.grade != Grade.RIGHT
    ]
    return "\n".join([*lines, ""])


def _end(text: str) -> str:
    return json.dumps(text[-SHOWN_CHARACTERS:])


if __name__ == "__main__":
    main()
