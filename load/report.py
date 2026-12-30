import json
import re
import sys
from pathlib import Path
from statistics import median, quantiles
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel

from local_llm_platform.quality.grading import Question, is_right

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

QUESTIONS = Path("trials/model/questions.json")
VARIANTS = ("baseline", "requests-8", "requests-8-cache", "context-8192", "8-bit")
GIB = 1024**3
TWO_DECIMALS_BELOW = 10


class Speed(BaseModel):
    clients: int
    requests: int
    input_tokens: int
    tokens_per_second: float
    first_token_ms: list[float]
    next_token_ms: list[float]


class Reply(BaseModel):
    id: str
    text: str
    finish_reason: str


class Run(BaseModel):
    number: int
    commit: str
    started: str
    hardware: str
    versions: str
    before: str
    after: str

    @classmethod
    def read(cls, path: Path) -> Self:
        number = path.parent.name.removeprefix("round-")
        saved = json.loads(path.read_text("utf-8"))
        return cls.model_validate({**saved, "number": number})


class ModelRun(Run):
    model: str
    flags: str
    start_seconds: float
    cold: Speed
    warm: list[Speed]
    long_prompt: Speed
    preemptions: float
    gpu_percent_at_4_clients: list[int]
    peak_bytes: list[int]
    replies: list[Reply]

    @property
    def cache_bytes(self) -> int:
        return _setting(self.flags, "kv-cache-memory-bytes")

    def at(self, clients: int) -> Speed:
        return next(speed for speed in self.warm if speed.clients == clients)

    def right_answers(self, questions: list[Question]) -> int:
        replies = {reply.id: reply for reply in self.replies}
        return sum(
            replies[question["id"]].finish_reason == "stop"
            and is_right(question, replies[question["id"]].text)
            for question in questions
        )


class CacheRun(BaseModel):
    commit: str
    flags: str
    cache_bytes: int
    wired_growth_bytes: int
    largest_footprint_bytes: int


class Times(BaseModel):
    med: float


class Logged(BaseModel):
    first_piece_ms: float
    first_piece_95_ms: float
    last_piece_ms: float


class Step(BaseModel):
    target: str
    clients: int
    seconds: float
    complete: int
    platform_full: int
    answer_tokens: int
    whole_answer_ms: Times
    logged: Logged | None


class GatewayRun(Run):
    is_fake: bool = False
    limits: str
    steps: list[Step]


def main(folder: Path) -> None:
    questions: list[Question] = json.loads(QUESTIONS.read_text("utf-8"))
    models = {
        variant: runs
        for variant in VARIANTS
        if (runs := _read(ModelRun, folder, variant))
    }
    gateway = _read(GatewayRun, folder, "gateway")
    cache = _read_cache(folder / "cache.jsonl")
    parts: list[list[str]] = []
    if any(run.is_fake for run in gateway):
        if models or cache or not all(run.is_fake for run in gateway):
            sys.exit(f"{folder} has rounds with the fake model beside real ones")
        parts.append(["Made with the fake model. No number is about a real one."])
    if rounds := [*(run for runs in models.values() for run in runs), *gateway]:
        parts += [
            _about(rounds),
            [
                f"{name}: {runs[0].model} {runs[0].flags}"
                for name, runs in models.items()
            ],
            _speed_table(models),
            _cost_table(models, questions),
            *_gateway_tables(gateway),
            _table_of_the_mac({**models, "gateway": gateway}),
        ]
    if cache:
        parts += [
            [f"cache runs on commit {commit}" for commit in _commits(cache)],
            _cache_table(cache),
        ]
    if not parts:
        sys.exit(f"{folder} has no measurements")
    sys.stdout.write("\n\n".join("\n".join(part) for part in parts if part) + "\n")


def _read[R: Run](kind: type[R], folder: Path, name: str) -> list[R]:
    runs = [
        _parse(kind.read, path, str(path))
        for path in folder.glob(f"round-*/{name}.json")
    ]
    return sorted(runs, key=lambda run: run.number)


def _read_cache(path: Path) -> list[CacheRun]:
    if not path.exists():
        return []
    lines = path.read_text("utf-8").splitlines()
    return [
        _parse(CacheRun.model_validate_json, line, f"line {number} of {path}")
        for number, line in enumerate(lines, 1)
    ]


def _parse[S, R](read: Callable[[S], R], saved: S, place: str) -> R:
    try:
        return read(saved)
    except ValueError:
        sys.exit(
            f"{place} is not a measurement that this report can read, such as when "
            "it is empty or cut off. Remove it and measure again",
        )


def _commits(runs: Sequence[Run] | Sequence[CacheRun]) -> list[str]:
    return sorted({run.commit for run in runs})


def _about(rounds: Sequence[Run]) -> list[str]:
    began = [run.started for run in rounds]
    return [
        *(f"rounds on commit {commit}" for commit in _commits(rounds)),
        *sorted({f"{run.hardware}, {run.versions}" for run in rounds}),
        f"from {min(began)} to {max(began)}",
    ]


def _speed_table(models: dict[str, list[ModelRun]]) -> list[str]:
    return _table(
        {
            "tokens/s, 1 client": lambda run: run.at(1).tokens_per_second,
            "tokens/s, 4": lambda run: run.at(4).tokens_per_second,
            "tokens/s, 8": lambda run: run.at(8).tokens_per_second,
            "first token ms, cold": lambda run: run.cold.first_token_ms[0],
            "first token ms, 1": lambda run: median(run.at(1).first_token_ms),
            "first token ms, 4, p95": lambda run: _most(run.at(4).first_token_ms),
            "first token ms, 8, p95": lambda run: _most(run.at(8).first_token_ms),
            "next token ms, 4, p95": lambda run: _most(run.at(4).next_token_ms),
            "next token ms, 8, p95": lambda run: _most(run.at(8).next_token_ms),
        },
        models,
    )


def _cost_table(
    models: dict[str, list[ModelRun]],
    questions: list[Question],
) -> list[str]:
    return _table(
        {
            "right of 20": lambda run: run.right_answers(questions),
            "GiB, peak and cache, largest process": lambda run: (
                (max(run.peak_bytes) + run.cache_bytes) / GIB
            ),
            "GiB, peaks and cache, all": lambda run: (
                (sum(run.peak_bytes) + run.cache_bytes) / GIB
            ),
            "start s": lambda run: run.start_seconds,
            "longest prompt, tokens": lambda run: run.long_prompt.input_tokens,
            "first token s, longest prompt": lambda run: (
                median(run.long_prompt.first_token_ms) / 1000
            ),
            "preemptions": lambda run: run.preemptions,
            "GPU %, 4 clients, median": lambda run: (
                median(run.gpu_percent_at_4_clients)
            ),
        },
        models,
    )


def _gateway_tables(runs: list[GatewayRun]) -> list[list[str]]:
    steps: dict[str, list[Step]] = {}
    logged: dict[str, list[Logged]] = {}
    for step in (step for run in runs for step in run.steps):
        name = f"{step.target}, {step.clients}"
        steps.setdefault(name, []).append(step)
        if step.logged:
            logged.setdefault(name, []).append(step.logged)
    seen = _table(
        {
            "whole answers": lambda step: step.complete,
            "refused, platform full": lambda step: step.platform_full,
            "tokens/s": lambda step: step.answer_tokens / step.seconds,
            "whole answer ms": lambda step: step.whole_answer_ms.med,
        },
        steps,
    )
    from_the_log = _table(
        {
            "first byte ms": lambda times: times.first_piece_ms,
            "first byte ms, p95": lambda times: times.first_piece_95_ms,
            "last byte ms": lambda times: times.last_piece_ms,
        },
        logged,
    )
    return [seen, from_the_log]


def _cache_table(measured: Sequence[CacheRun]) -> list[str]:
    runs: dict[str, list[CacheRun]] = {}
    for run in measured:
        requests = _setting(run.flags, "max-num-seqs")
        name = f"{requests} requests, {run.cache_bytes // 1024**2} MiB cache"
        runs.setdefault(name, []).append(run)
    return _table(
        {
            "GiB locked by macOS, growth": lambda run: run.wired_growth_bytes / GIB,
            "GiB in macOS' number, largest process": lambda run: (
                run.largest_footprint_bytes / GIB
            ),
        },
        runs,
    )


def _table_of_the_mac(everything: Mapping[str, Sequence[Run]]) -> list[str]:
    return [
        _row(["round", "", "before", "after"]),
        _row(["---"] * 4),
        *(
            _row([str(run.number), name, run.before, run.after])
            for name, runs in everything.items()
            for run in runs
        ),
    ]


def _table[R](
    columns: dict[str, Callable[[R], float]],
    rows: dict[str, list[R]],
) -> list[str]:
    if not rows:
        return []
    return [
        _row(["", *columns]),
        _row(["---"] * (len(columns) + 1)),
        *(
            _row([name, *(_spread(map(value, runs)) for value in columns.values())])
            for name, runs in rows.items()
        ),
    ]


def _row(cells: list[str]) -> str:
    return f"| {' | '.join(cells)} |"


def _setting(flags: str, name: str) -> int:
    found = re.search(rf"--{name}=(\d+)", flags)
    if found is None:
        message = f"the flags have no --{name}"
        raise ValueError(message)
    return int(found[1])


def _spread(values: Iterable[float]) -> str:
    numbers = sorted(values)
    middle, low, high = map(_short, (median(numbers), numbers[0], numbers[-1]))
    return middle if low == high else f"{middle} ({low} to {high})"


def _short(value: float) -> str:
    digits = 2 if value < TWO_DECIMALS_BELOW else 1
    return f"{value:.{digits}f}".rstrip("0").rstrip(".")


def _most(values: list[float]) -> float:
    return quantiles(values, n=20, method="inclusive")[-1]


if __name__ == "__main__":
    match sys.argv:
        case [_, folder]:
            main(Path(folder))
        case _:
            sys.exit("usage: python -m load.report <folder>")
