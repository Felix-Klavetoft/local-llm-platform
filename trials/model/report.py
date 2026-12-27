import json
import sys
from pathlib import Path
from statistics import median
from typing import TypedDict

from local_llm_platform.quality.grading import Question, is_right

HEADINGS = (
    "model",
    "right answers of 20, by round",
    "ms to first token, 1 client",
    "tokens per second, 1 client",
    "tokens per second, 4 clients",
    "GB at most, largest process",
    "GB at most, all processes",
)


class Reply(TypedDict):
    id: str
    text: str
    finish_reason: str


class Speed(TypedDict):
    median_ttft_ms: float
    output_throughput: float


def main(folder: Path) -> None:
    path = Path(__file__).with_name("questions.json")
    questions: list[Question] = json.loads(path.read_text("utf-8"))
    rows = [HEADINGS, ("---",) * len(HEADINGS)]
    wrong: list[str] = []
    for model in sorted({run.name for run in folder.glob("round-*/*")}):
        runs = sorted(folder.glob(f"round-*/{model}"))
        missed = [_missed(questions, run) for run in runs]
        one = [_speed(run / "clients-1.json") for run in runs]
        four = [_speed(run / "clients-4.json") for run in runs]
        memory = [_memory(run / "peak-bytes") for run in runs]
        rows.append(
            (
                model,
                " ".join(str(len(questions) - len(lines)) for lines in missed),
                _spread([speed["median_ttft_ms"] for speed in one]),
                _spread([speed["output_throughput"] for speed in one]),
                _spread([speed["output_throughput"] for speed in four]),
                _spread([max(processes) for processes in memory]),
                _spread([sum(processes) for processes in memory]),
            ),
        )
        for run, lines in zip(runs, missed, strict=True):
            wrong += [f"{run.parent.name} {model} {line}" for line in lines]
    table = [f"| {' | '.join(row)} |" for row in rows]
    sys.stdout.write("\n".join([*table, "", "Not right:", *wrong, ""]))


def _missed(questions: list[Question], run: Path) -> list[str]:
    replies: dict[str, Reply] = {}
    for line in (run / "replies.jsonl").read_text("utf-8").splitlines():
        reply: Reply = json.loads(line)
        replies[reply["id"]] = reply
    missed: list[str] = []
    for question in questions:
        reply = replies[question["id"]]
        if reply["finish_reason"] != "stop" or not is_right(question, reply["text"]):
            end = json.dumps(reply["text"][-120:], ensure_ascii=False)
            missed.append(f"{question['id']} ({reply['finish_reason']}): {end}")
    return missed


def _speed(path: Path) -> Speed:
    speed: Speed = json.loads(path.read_text("utf-8"))
    return speed


def _memory(path: Path) -> list[float]:
    return [int(line) / 1024**3 for line in path.read_text().splitlines()]


def _spread(values: list[float]) -> str:
    return f"{median(values):.1f} ({min(values):.1f} to {max(values):.1f})"


if __name__ == "__main__":
    main(Path(sys.argv[1]))
