import json
from pathlib import Path

import pytest
from conftest import DATA_LEAD

from apex_benchmark.datalead import (
    CAP,
    INSTRUCTIONS,
    LIMIT,
    OVER_LIMIT,
    RETRY,
    DataLeadError,
    Question,
    answer_questions,
    read_questions,
    replies_json,
)
from apex_benchmark.release import load_release


class FakeLead:
    """Replies from a script, in order, and records every call."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, instructions: str, message: str) -> str:
        self.calls.append((instructions, message))
        return self.replies.pop(0) if self.replies else "From the day it was created."


def questions(n: int) -> list[Question]:
    return [Question(label=str(i + 1), text=f"Question {i + 1}?") for i in range(n)]


def test_the_lead_sees_each_question_with_the_sheet_and_nothing_else() -> None:
    lead = FakeLead()

    answer_questions(DATA_LEAD, questions(1), lead)

    instructions, message = lead.calls[0]
    assert instructions == INSTRUCTIONS
    assert json.loads(message) == {
        "question": "Question 1?",
        "fact_sheet": [{"kind": e.kind, "topic": e.topic, "answer": e.answer} for e in DATA_LEAD],
    }


def test_questions_past_the_limit_get_the_fixed_reply_without_a_call() -> None:
    lead = FakeLead()

    replies = answer_questions(DATA_LEAD, questions(LIMIT + 2), lead)

    assert len(lead.calls) == LIMIT
    assert [r.answer for r in replies[LIMIT:]] == [OVER_LIMIT, OVER_LIMIT]
    assert [r.label for r in replies] == [str(i + 1) for i in range(LIMIT + 2)]


def test_a_reply_over_the_cap_is_asked_again_then_refused() -> None:
    too_long = "x" * (CAP + 1)

    retried = FakeLead(too_long, "Every account.")
    assert answer_questions(DATA_LEAD, questions(1), retried)[0].answer == "Every account."
    assert retried.calls[1][1].endswith(RETRY)

    with pytest.raises(DataLeadError, match="no reply within"):
        answer_questions(DATA_LEAD, questions(1), FakeLead(too_long, "", too_long))


def test_a_question_without_text_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "questions.json"
    path.write_text(json.dumps({"questions": [{"label": "1", "text": "What counts as new?"}, {"label": "2"}]}))

    with pytest.raises(DataLeadError, match="question 2 has no text"):
        read_questions(path)


@pytest.mark.parametrize("content", ['[{"text": "x"}]', '{"question": []}', '{"questions": ["What counts as new?"]}'])
def test_a_malformed_questions_file_is_explained(tmp_path: Path, content: str) -> None:
    path = tmp_path / "questions.json"
    path.write_text(content)

    with pytest.raises(DataLeadError):
        read_questions(path)


def test_replies_keep_their_labels_in_order(release_dir: Path) -> None:
    release = load_release(release_dir)
    replies = answer_questions(release.data_lead, [Question("3a", "When is an account new?")], FakeLead("Created."))

    assert json.loads(replies_json(replies)) == {"questions": [{"label": "3a", "answer": "Created."}]}
