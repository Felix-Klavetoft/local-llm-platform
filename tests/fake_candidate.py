import asyncio
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict
from starlette.responses import JSONResponse, Response
lazy from starlette.requests import Request

from local_llm_platform.quality.approval import read_questions
from tests.fake_model import WRONG_ANSWER, right_answer
lazy from local_llm_platform.quality.grading import Question

KEY = "made-up-key"


class Message(BaseModel):
    role: Literal["user"]
    content: str


class Chat(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    messages: tuple[Message]
    temperature: Literal[0]
    max_completion_tokens: Literal[512]


async def answer(model: list[str], question: Question) -> Response:
    text = right_answer(question)
    finish_reason = "stop"
    match model:
        case ["failing"]:
            return JSONResponse({"error": {"message": "made-up error"}}, 500)
        case ["unreadable"]:
            return Response("made-up text")
        case ["broken"]:
            text = None
            finish_reason = "error"
        case ["repeats-key"]:
            text = f"Bearer {KEY}"
        case ["slow"]:
            await asyncio.sleep(3600)
        case ["empty"]:
            text = ""
        case ["unfinished"]:
            finish_reason = "length"
        case ["wrong", *names] if not names or question["id"] in names:
            text = WRONG_ANSWER
        case _:
            pass
    message = {"role": "assistant", "content": text}
    choice = {"index": 0, "message": message, "finish_reason": finish_reason}
    return JSONResponse({"object": "chat.completion", "choices": [choice]})


def create_app() -> FastAPI:
    app = FastAPI()
    questions = read_questions()
    known = {
        question["prompt"]: question
        for question in questions["must_be_right"] + questions["others"]
    }

    @app.post("/v1/chat/completions")
    async def chat(request: Request, chat: Chat) -> Response:
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return Response(status_code=401)
        return await answer(chat.model.split(), known[chat.messages[0].content])

    return app
