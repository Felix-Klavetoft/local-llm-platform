import asyncio
import json
from contextlib import contextmanager
from http import HTTPStatus
from itertools import count
from uuid import uuid4
lazy from collections.abc import AsyncGenerator, Generator

from fastapi import FastAPI
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel
from starlette.responses import JSONResponse, Response, StreamingResponse
lazy from starlette.requests import Request

from local_llm_platform.quality.approval import read_questions
lazy from local_llm_platform.quality.grading import Question

MODEL = "made-up-model"
KEY = "made-up-key-of-the-relay-in-32-chars"
CANDIDATE = "made-up-candidate"
EXTRA_TOKENS = {CANDIDATE: 5}
SLOW_SECONDS = 1.2
BREAKS_EACH = 5
WRONG_ANSWER = "Answer: a made-up wrong answer"

type Json = dict[str, object]


def right_answer(question: Question) -> str:
    match question["kind"]:
        case "json":
            return json.dumps(question["expected"])
        case "text":
            return f"Answer: {question['expected'][0]}"
        case "number":
            return f"Answer: {question['expected']}"


QUESTIONS = read_questions()
RIGHT_ANSWERS = {
    question["prompt"]: right_answer(question)
    for question in QUESTIONS["must_be_right"] + QUESTIONS["others"]
}


class ModelCrashedError(Exception):
    pass


class Calls:
    def __init__(self) -> None:
        self.received: list[Json] = []
        self.counted = 0
        self.open = 0
        self.released = asyncio.Event()
        self.generations: dict[str, str] = {}
        self.lingering: set[str] = set()
        self.status_of_generations = HTTPStatus.OK
        self.stopped_version = ""
        self.hanging_version = ""
        self.behaviors: dict[str, str] = {}
        self.streams = count(1)
        self.metrics = CollectorRegistry()
        self.token_times = [
            Histogram(name, "Made-up.", ["model_name"], registry=self.metrics).labels(
                MODEL,
            )
            for name in (
                "vllm:time_to_first_token_seconds",
                "vllm:inter_token_latency_seconds",
            )
        ]
        self.gpu_metrics = CollectorRegistry()
        self.gpu_seconds = Counter(
            "mac_gpu_busy_seconds",
            "Made-up.",
            registry=self.gpu_metrics,
        )

    async def behave(self, version: str, chat: Chat) -> None:
        behavior = self.behaviors.get(version)
        last = chat.messages[-1]
        if last.content in RIGHT_ANSWERS:
            if behavior == "silent":
                await asyncio.sleep(3600)
            is_wrong = behavior == "wrong"
            last.content = WRONG_ANSWER if is_wrong else RIGHT_ANSWERS[last.content]
        breaks = behavior == "failing" and next(self.streams) % BREAKS_EACH == 0
        if chat.stream and breaks:
            last.content = f"cut {last.content}"
        if chat.stream and behavior == "slow":
            await asyncio.sleep(SLOW_SECONDS)

    def count_work(self) -> None:
        self.gpu_seconds.inc(0.5)
        for times in self.token_times:
            times.observe(0.01)

    @contextmanager
    def count_open(self) -> Generator[None]:
        self.open += 1
        try:
            yield
        finally:
            self.open -= 1

    def start(self, generation: str, *, lingers: bool) -> bool:
        if generation in self.generations:
            return False
        self.generations[generation] = "running"
        if lingers:
            self.lingering.add(generation)
        return True

    @contextmanager
    def generate(self, generation: str) -> Generator[None]:
        with self.count_open():
            try:
                yield
            finally:
                if generation not in self.lingering:
                    self.generations[generation] = "ended"


async def wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def wait_for_release(calls: Calls, request: Request) -> None:
    waits = [
        asyncio.create_task(calls.released.wait()),
        asyncio.create_task(wait_for_disconnect(request)),
    ]
    with calls.count_open():
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    for each in waits:
        each.cancel()


class Message(BaseModel):
    content: str


class Prompt(BaseModel):
    messages: list[Message]

    @property
    def last_words(self) -> list[str]:
        return self.messages[-1].content.split(" ")

    @property
    def tokens(self) -> int:
        return sum(len(message.content.split()) for message in self.messages)


class StreamOptions(BaseModel):
    include_usage: bool = False


class Chat(Prompt):
    max_completion_tokens: int
    stream: bool = False
    stream_options: StreamOptions = StreamOptions()


def chunk(delta: Json, finish_reason: str | None = None) -> bytes:
    choice = {"index": 0, "delta": delta, "finish_reason": finish_reason}
    return event({"object": "chat.completion.chunk", "choices": [choice]})


def event(data: Json) -> bytes:
    return b"data: " + json.dumps(data, ensure_ascii=False).encode() + b"\n\n"


def pieces(chat: Chat) -> list[bytes]:
    said = chat.last_words[: chat.max_completion_tokens]
    finish_reason = "stop" if said == chat.last_words else "length"
    usage = {"prompt_tokens": chat.tokens, "completion_tokens": len(said)}
    if chat.last_words[0] == "unreported":
        usage = None
    if chat.last_words[0] == "miscounted":
        usage = {"prompt_tokens": chat.tokens, "completion_tokens": True}
    if chat.last_words[0] == "reports":
        prompt, answer = map(int, chat.last_words[1:])
        usage = {"prompt_tokens": prompt, "completion_tokens": answer}
    if chat.stream:
        with_usage = [event({"choices": [], "usage": usage})] if usage else []
        if chat.last_words[0] == "error":
            with_usage = [event({"error": {"message": "made-up error"}})]
        return [
            chunk({"role": "assistant", "content": ""}),
            *(chunk({"content": f"{word} "}) for word in said),
            chunk({}, finish_reason),
            *(with_usage if chat.stream_options.include_usage else []),
            b"data: [DONE]\n\n",
        ]
    message = {"role": "assistant", "content": " ".join(said)}
    choice = {"index": 0, "message": message, "finish_reason": finish_reason}
    answer = json.dumps(
        {"object": "chat.completion", "choices": [choice], "usage": usage},
        ensure_ascii=False,
    ).encode()
    return [answer[:10], answer[10:]]


async def send_pieces(chat: Chat, released: asyncio.Event) -> AsyncGenerator[bytes]:
    first, *rest = pieces(chat)
    yield first
    match chat.last_words:
        case ["stall" | "linger", *_]:
            await asyncio.Event().wait()
        case ["hold", *_]:
            await released.wait()
        case ["crash", *_]:
            raise ModelCrashedError
        case ["cut", *_]:
            return
        case _:
            pass
    for piece in rest:
        yield piece


def add_controls(app: FastAPI, calls: Calls) -> None:
    @app.get("/calls")
    def show_calls() -> Json:
        return {
            "received": calls.received,
            "counted": calls.counted,
            "open": calls.open,
        }

    @app.delete("/calls")
    async def forget_calls() -> None:
        calls.received.clear()
        calls.counted = 0
        calls.released.clear()
        calls.status_of_generations = HTTPStatus.OK
        calls.stopped_version = ""
        calls.hanging_version = ""
        calls.behaviors.clear()

    @app.post("/release")
    async def release() -> None:
        calls.released.set()
        calls.generations |= dict.fromkeys(calls.lingering, "ended")
        calls.lingering.clear()

    @app.get("/generations/{generation}")
    async def show_generation(request: Request, generation: str) -> Response:
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return Response(status_code=401)
        state = calls.generations.setdefault(generation, "unknown")
        return JSONResponse({"state": state}, calls.status_of_generations)

    @app.get("/metrics")
    @app.get("/metrics/gpu")
    async def show_metrics(request: Request) -> Response:
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return Response(status_code=401)
        is_gpu = request.url.path == "/metrics/gpu"
        text = generate_latest(calls.gpu_metrics if is_gpu else calls.metrics)
        return Response(text, media_type=CONTENT_TYPE_LATEST)

    @app.put("/status-of-generations/{status}")
    async def change_status_of_generations(status: int) -> None:
        calls.status_of_generations = HTTPStatus(status)


def add_health_and_counting(app: FastAPI, calls: Calls) -> None:
    @app.put("/hanging-version/{version}")
    async def let_version_hang(version: str) -> None:
        calls.hanging_version = version

    @app.put("/stopped-version/{version}")
    async def stop_version(version: str) -> None:
        calls.stopped_version = version

    @app.put("/behaviors/{version}/{behavior}")
    async def change_behavior(version: str, behavior: str) -> None:
        calls.behaviors[version] = behavior

    @app.get("/versions/{version}/health")
    def health(request: Request, version: str) -> Response:
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return Response(status_code=401)
        return Response(status_code=503 if version == calls.stopped_version else 200)

    @app.post("/versions/{version}/tokenize", response_model=None)
    async def tokenize(
        request: Request,
        prompt: Prompt,
        version: str,
    ) -> Json | Response:
        calls.counted += 1
        if prompt.last_words[0] == "count":
            return Response(" ".join(prompt.last_words[1:]))
        if version == calls.hanging_version or prompt.last_words[0] == "uncounted":
            await wait_for_release(calls, request)
        if version == calls.stopped_version:
            return Response(status_code=503)
        tokens = [1] * (prompt.tokens + EXTRA_TOKENS.get(version, 0))
        return {"count": len(tokens), "max_model_len": 4096, "tokens": tokens}


def create_app() -> FastAPI:
    app = FastAPI()
    calls = Calls()

    add_controls(app, calls)
    add_health_and_counting(app, calls)

    @app.post("/versions/{version}/v1/chat/completions")
    async def chat(request: Request, version: str) -> Response:
        body = await request.body()
        chat = Chat.model_validate_json(body)
        if version == calls.stopped_version:
            return Response(status_code=503)
        await calls.behave(version, chat)
        calls.received.append(
            {
                "version": version,
                "headers": dict(request.headers),
                "body": json.loads(body),
            },
        )
        generation = request.headers.get("generation-id", uuid4().hex)
        if not calls.start(generation, lingers=chat.last_words[0] == "linger"):
            return Response(status_code=HTTPStatus.CONFLICT)
        calls.count_work()
        match chat.last_words:
            case ["status", status, *words]:
                calls.generations[generation] = "ended"
                error = {"error": {"message": " ".join(words)}}
                return JSONResponse(error, HTTPStatus(int(status)))
            case ["raw", *words]:
                calls.generations[generation] = "ended"
                return Response(" ".join(words))
            case ["wait", *_]:
                with calls.generate(generation):
                    await wait_for_disconnect(request)
                return Response()
            case _:
                return StreamingResponse(track(chat, generation))

    async def track(chat: Chat, generation: str) -> AsyncGenerator[bytes]:
        with calls.generate(generation):
            async for piece in send_pieces(chat, calls.released):
                yield piece

    return app
