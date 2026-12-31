import pytest

from local_llm_platform.quality.grading import (
    JsonQuestion,
    NumberQuestion,
    Question,
    TextQuestion,
    is_right,
)

TOTAL: NumberQuestion = {
    "id": "total",
    "kind": "number",
    "prompt": "",
    "expected": 1692.3,
    "allowed_words": ["euros", "eur", "€"],
}
BOXES: NumberQuestion = {
    "id": "boxes",
    "kind": "number",
    "prompt": "",
    "expected": 23,
    "allowed_words": ["boxes"],
}
REFERENCE: TextQuestion = {
    "id": "reference",
    "kind": "text",
    "prompt": "",
    "expected": ["KX-7731"],
}
DAY: TextQuestion = {
    "id": "day",
    "kind": "text",
    "prompt": "",
    "expected": ["2027-05-07", "7 May 2027"],
}
ORDER: JsonQuestion = {
    "id": "order",
    "kind": "json",
    "prompt": "",
    "expected": {"count": 1, "paid": True},
}


@pytest.mark.parametrize(
    ("question", "reply"),
    [
        (TOTAL, "1692.3"),
        (TOTAL, "First 672.30, then 1020.\n\n**Answer:** 1,692.30 euros."),
        (TOTAL, "Answer: €1692,30"),
        (TOTAL, "Answer: $1692.3$"),
        (TOTAL, "ANSWER:\n\\boxed{1 692.3}"),
        (TOTAL, "Answer:\r\n1692.30"),
        (BOXES, "Answer: \uff12\uff13 boxes"),
        (REFERENCE, "Answer: KX-\uff17731"),
        (DAY, "Answer: **2027-05-07**"),
        (DAY, "It moved twice. Answer: 7 may 2027."),
        (DAY, "**Answer:**\n2027-05-07\n\nThe delivery moved twice."),
        (DAY, "Answer: 2027-05-07\nCommon wrong answer: 2027-05-14"),
        (DAY, "Answer: 2027-05-14\n**Final** Answer: 2027-05-07"),
        (ORDER, '{"paid": true, "count": 1.0}'),
        (ORDER, '```json\n{\n  "count": 1,\n  "paid": true\n}\n```'),
    ],
)
def test_a_right_answer_passes_in_another_form(question: Question, reply: str) -> None:
    assert is_right(question, reply)


@pytest.mark.parametrize(
    ("question", "reply"),
    [
        (TOTAL, ""),
        (TOTAL, "Answer: 1692"),
        (TOTAL, "Answer: -1692.3"),
        (TOTAL, "Answer: -EUR 1692.30"),
        (TOTAL, "Answer:\n-EUR 1692.30"),
        (TOTAL, "Answer: 1692.3 or 1767"),
        (TOTAL, "Answer: 1692.3 dollars"),
        (TOTAL, "Answer: 1692.3\n\nNo, that is wrong.\n\nAnswer: 1767"),
        (BOXES, "Answer: 2³"),
        (BOXES, "Answer: ²3 boxes"),
        (BOXES, "Answer: $2³$"),
        (BOXES, "Answer: \\boxed{2³}"),
        (BOXES, "Answer: 2₃"),
        (BOXES, "Answer: 2③"),
        (REFERENCE, "Answer: KX-773¹"),
        (DAY, "Answer: 2027-05-14"),
        (DAY, "Answer: not 2027-05-07"),
        (DAY, "2027-05-07\n\nNo, it is 2027-05-14."),
        (DAY, "Answer: 2027-05-14\nCommon wrong answer: 2027-05-07"),
        (DAY, "Answer: 2027-05-07\n**Final** Answer: 2027-05-14"),
        (ORDER, '{"count": 1, "paid": 1}'),
        (ORDER, '{"count": 1, "paid": true, "note": ""}'),
        (ORDER, 'The order is {"count": 1, "paid": true}'),
        (ORDER, "null"),
    ],
)
def test_a_wrong_answer_fails(question: Question, reply: str) -> None:
    assert not is_right(question, reply)
