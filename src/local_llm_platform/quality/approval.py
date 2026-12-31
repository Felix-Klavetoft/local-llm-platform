import asyncio
import json
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import Literal, TypedDict

import httpx2
from pydantic import BaseModel, ValidationError

from local_llm_platform.quality.grading import Question, is_right

QUESTIONS = Path(__file__).with_name("questions.json")
SETTINGS = {"temperature": 0, "max_completion_tokens": 512}
SECONDS_PER_ANSWER = 60


class QuestionSet(TypedDict):
    must_be_right: list[Question]
    others_right_at_least: int
    others: list[Question]


class Message(BaseModel):
    content: str


class Choice(BaseModel):
    message: Message
    finish_reason: Literal["stop", "length"]


class Chat(BaseModel):
    choices: tuple[Choice]


class Grade(StrEnum):
    RIGHT = "right"
    WRONG = "wrong"
    EMPTY = "empty"
    UNFINISHED = "unfinished"


class Answer(BaseModel):
    question: str
    must_be_right: bool
    grade: Grade
    text: str


@dataclass(frozen=True)
class Verdict:
    result: Literal["approved", "refused"]
    reasons: list[str]
    answers: list[Answer]
    has_ended: bool


class NoAnswerError(Exception):
    pass


def read_questions() -> QuestionSet:
    questions: QuestionSet = json.loads(QUESTIONS.read_text("utf-8"))
    return questions


async def judge(client: httpx2.AsyncClient, model: str) -> Verdict:
    questions = read_questions()
    answers: list[Answer] = []
    failure = None
    for question in questions["must_be_right"] + questions["others"]:
        try:
            choice = await _ask(client, model, question["prompt"])
        except NoAnswerError as error:
            failure = f"no answer to {question['id']}, and the test stopped: {error}"
            break
        text = choice.message.content
        answers.append(
            Answer(
                question=question["id"],
                must_be_right=question in questions["must_be_right"],
                grade=_grade(question, choice.finish_reason, text),
                text=text,
            ),
        )
    reasons = [
        f"{answer.question} must be right, and the answer is {answer.grade}"
        for answer in answers
        if answer.must_be_right and answer.grade != Grade.RIGHT
    ]
    others_right = sum(
        answer.grade == Grade.RIGHT for answer in answers if not answer.must_be_right
    )
    needed = questions["others_right_at_least"]
    if failure:
        reasons.append(failure)
    elif others_right < needed:
        reasons.append(
            f"{others_right} of the {len(questions['others'])} other answers are "
            f"right, and at least {needed} have to be",
        )
    result = "refused" if reasons else "approved"
    return Verdict(result, reasons, answers, has_ended=failure is None)


async def _ask(client: httpx2.AsyncClient, model: str, prompt: str) -> Choice:
    messages = [{"role": "user", "content": prompt}]
    try:
        async with asyncio.timeout(SECONDS_PER_ANSWER):
            answer = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": messages, **SETTINGS},
            )
    except TimeoutError:
        message = f"it took more than {SECONDS_PER_ANSWER} seconds"
        raise NoAnswerError(message) from None
    except httpx2.HTTPError as error:
        message = f"the connection failed with {type(error).__name__}"
        raise NoAnswerError(message) from None
    if answer.status_code != HTTPStatus.OK:
        message = f"the model server answered with status {answer.status_code}"
        raise NoAnswerError(message)
    try:
        return Chat.model_validate_json(answer.content).choices[0]
    except ValidationError:
        message = "the answer is not one text that ended with stop or length"
        raise NoAnswerError(message) from None


def _grade(question: Question, finish_reason: str, text: str) -> Grade:
    if finish_reason == "length":
        return Grade.UNFINISHED
    if not text.strip():
        return Grade.EMPTY
    return Grade.RIGHT if is_right(question, text) else Grade.WRONG
