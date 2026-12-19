"""The workflow step kind ``input``: its config and the rules of an answer.

An ``input`` step asks a person a question and waits (the mechanics are the
approval step's, ``agents/workflow_approvals.py``); the typed answer goes on
to the next step as one more source, ``input#<position>``. This module holds
only what is particular to it and needs nothing but pydantic and the
standard library, so ``agents/step_kinds.py`` (the step kind registry) and
``agents/workflow_approvals.py`` (the decision) both read it without pulling
each other in:

* ``InputConfig`` -- exactly ``title`` (one line, as the approval's),
  ``question`` and ``expires_after_hours``.
* ``check_answer`` -- the one reading of an answer, for ``decide`` and the
  two decision routes alike.

The question and the answer are texts of several lines: line feeds and tabs
are allowed, every other control character, a format character (a bidi
override, a zero-width space), a line or paragraph separator and a lone
surrogate (no database column can store it) are refused, and so is
whitespace at either end (refused, never trimmed: a value is stored exactly
as checked). A refusal names the field and the rule, never the text.
"""

from __future__ import annotations

import unicodedata
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from agents.loc_fields import one_line_text

INPUT_KIND = "input"

QUESTION_MAX = 2_000
ANSWER_MAX = 20_000

# Never in a question or an answer (a line feed and a tab are fine).
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_ALLOWED_CONTROLS = frozenset("\n\t")

MULTILINE_CONTROL_RULE = (
    "must not hold control or format characters other than line feeds and tabs"
)
EDGE_RULE = "must not begin or end with whitespace"

# The fixed texts of an answer's refusal (the routes answer them as 422).
ANSWER_REQUIRED_TEXT = "answer: required with the decision answer"
ANSWER_NOT_ALLOWED_TEXT = "answer: only with the decision answer"
ANSWER_TYPE_TEXT = "answer: must be text"
ANSWER_LENGTH_TEXT = "answer: must be 1 to 20,000 characters"
ANSWER_EDGE_TEXT = f"answer: {EDGE_RULE}"
ANSWER_CONTROL_TEXT = f"answer: {MULTILINE_CONTROL_RULE}"


def multiline_problem(value: str) -> str | None:
    """The rule ``value`` breaks as a text of several lines, else ``None``."""
    if value != value.strip():
        return EDGE_RULE
    for ch in value:
        if ch in _ALLOWED_CONTROLS:
            continue
        if unicodedata.category(ch) in _REFUSED_CATEGORIES:
            return MULTILINE_CONTROL_RULE
    return None


class InputConfig(BaseModel):
    """The config of an ``input`` step.

    ``title`` is what the list shows (the approval step's rule: one line,
    1 to 200 characters, no format character, no edge whitespace);
    ``question`` is what the person answers (1 to 2,000 characters, several
    lines allowed); ``expires_after_hours`` as for an approval: 1 to 720,
    a week by default.
    """

    model_config = ConfigDict(extra="forbid")

    title: StrictStr = Field(min_length=1, max_length=200)
    question: StrictStr = Field(min_length=1, max_length=QUESTION_MAX)
    expires_after_hours: StrictInt = Field(default=168, ge=1, le=720)

    @field_validator("title")
    @classmethod
    def _one_line(cls, v: str) -> str:
        if v != v.strip():
            raise ValueError(EDGE_RULE)
        one_line_text(v, refuse_format=True)
        return v

    @field_validator("question")
    @classmethod
    def _several_lines(cls, v: str) -> str:
        problem = multiline_problem(v)
        if problem is not None:
            raise ValueError(problem)
        return v


def check_answer(answer: Any) -> str:
    """The answer to an input step, or a ``ValueError`` with one of the
    fixed ``ANSWER_*_TEXT`` (never the value). ``None`` is ``required``."""
    if answer is None:
        raise ValueError(ANSWER_REQUIRED_TEXT)
    if not isinstance(answer, str):
        raise ValueError(ANSWER_TYPE_TEXT)
    if not answer or len(answer) > ANSWER_MAX:
        raise ValueError(ANSWER_LENGTH_TEXT)
    problem = multiline_problem(answer)
    if problem == EDGE_RULE:
        raise ValueError(ANSWER_EDGE_TEXT)
    if problem is not None:
        raise ValueError(ANSWER_CONTROL_TEXT)
    return answer
