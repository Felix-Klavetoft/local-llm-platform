import json
import re
import unicodedata
from decimal import Decimal
from itertools import groupby
from typing import Literal, NotRequired, TypedDict


class NumberQuestion(TypedDict):
    id: str
    kind: Literal["number"]
    prompt: str
    expected: float
    allowed_words: list[str]


class TextQuestion(TypedDict):
    id: str
    kind: Literal["text"]
    prompt: str
    expected: list[str]
    case_sensitive: NotRequired[bool]


class JsonQuestion(TypedDict):
    id: str
    kind: Literal["json"]
    prompt: str
    expected: object


type Question = NumberQuestion | TextQuestion | JsonQuestion

NUMBER = re.compile(r"(-?)(\d{1,3}(?:[, ]\d{3})+|\d+)(?:[.,](\d+))?")
LABEL = re.compile(r"answer[*_` ]*:[*_`\s]*", re.IGNORECASE)
BEFORE_LABEL = re.compile(r"(.*[.!?\d])?(final)?", re.IGNORECASE)
CODE_BLOCK = re.compile(r"```(?:json)?\s*\n(.*)\n```", re.DOTALL | re.IGNORECASE)


def is_right(question: Question, reply: str) -> bool:
    if question["kind"] == "json":
        return _json(reply) == _json(json.dumps(question["expected"]))
    if question["kind"] == "text":
        keep_case = question.get("case_sensitive", False)
        answer = _plain(_answer_line(reply), keep_case=keep_case)
        return answer in {
            _plain(expected, keep_case=keep_case) for expected in question["expected"]
        }
    answer = _plain(_answer_line(reply))
    for word in question["allowed_words"]:
        answer = answer.replace(word, " ")
    return _number(answer.strip()) == Decimal(str(question["expected"]))


def _answer_line(reply: str) -> str:
    value = reply
    for label in LABEL.finditer(reply):
        before = reply[: label.start()].rpartition("\n")[2]
        if BEFORE_LABEL.fullmatch(re.sub(r"[^\w.!?]|_", "", before)):
            value = reply[label.end() :].partition("\n")[0]
    return value


def _is_mark(character: str) -> bool:
    return character.isnumeric() and not character.isdecimal()


def _plain(text: str, *, keep_case: bool = False) -> str:
    text = "".join(
        each if is_mark else unicodedata.normalize("NFKC", each)
        for is_mark, group in groupby(text, _is_mark)
        for each in ["".join(group)]
    )
    if not keep_case:
        text = text.casefold()
    text = re.sub(r"\$(.*)\$", r"\1", text)
    text = re.sub(r"\\boxed\{(.*)\}", r"\1", text)
    text = re.sub(r"[*_`\"']", " ", text)
    return " ".join(text.split()).rstrip(" .")


def _number(text: str) -> Decimal | None:
    match = NUMBER.fullmatch(text)
    if match is None:
        return None
    sign, whole, decimals = match.groups()
    return Decimal(f"{sign}{re.sub('[, ]', '', whole)}.{decimals or 0}")


def _json(reply: str) -> str | None:
    block = CODE_BLOCK.fullmatch(reply.strip())
    try:
        value = json.loads(block[1] if block else reply, parse_float=_float)
        return json.dumps(value, sort_keys=True)
    except ValueError, RecursionError:
        return None


def _float(text: str) -> float:
    value = float(text)
    return int(value) if value.is_integer() else value
