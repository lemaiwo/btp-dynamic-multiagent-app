"""Workflow approvals for the admin UIs: ``/admin/api/workflow-approvals``.

A workflow step of kind ``approval`` waits for an admin
(``agents/workflow_approvals.py``). These routes list the approvals, show one
with what the approver reads, and record a decision:

* ``GET  /admin/api/workflow-approvals?status=`` -- ``waiting`` (default),
  ``approved``, ``rejected``, ``expired`` or ``all``; newest first, at most
  200; never the ``text`` or the ``note``.
* ``GET  /admin/api/workflow-approvals/{id}`` -- one approval with ``text``
  and ``note``.
* ``POST /admin/api/workflow-approvals/{id}/decision`` -- exactly
  ``{"decision": "approve" | "reject" | "answer", "note"?: str,
  "answer"?: str}``; answers the approval as the GET does. An input step
  (``kind`` ``input``) takes ``answer`` (with ``answer``) or ``reject``, an
  approval ``approve`` or ``reject``; the other is a 422.

Every item carries ``kind`` (``approval`` | ``input``); the one-item answer
adds ``answer`` (an input step's, once answered).

The inbox (``agents/inbox_routes.py``) reads and decides through the same
helpers (``read_decision_body``, ``decide_or_refuse``, ``names_for``): one
order of refusals, one set of fixed texts, one decide path
(``workflow_approvals.decide``).

``agents/admin.py`` includes this router under its ``/admin`` prefix; each
route carries ``require_admin`` itself, as the notification and OData routes
do. The decision body is read raw (at most ``BODY_MAX`` bytes, counted while
reading) and checked here, so every refusal is one fixed text and nothing a
caller sent comes back or reaches a log line. An id that cannot be one
(``ID_RE``) is the same 404 as an unknown one, before anything is read.

The decider is ``current_principal`` (bound by the app's middleware from the
validated token), never anything of the request. The approval text is model
and SAP output: a client renders it as text, never as HTML.

This module imports ``agents.auth``, ``agents.db`` and
``agents.workflow_approvals`` only, never ``agents.admin`` (which imports it
at the end of the module).
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from agents.auth import current_principal, require_admin
from agents.db import (
    SessionLocal,
    WorkflowApproval,
    WorkflowItemRun,
    WorkflowRun,
    get_workflow_approval,
    list_workflow_approvals,
)
from agents.step_input import ANSWER_NOT_ALLOWED_TEXT, INPUT_KIND, check_answer
from agents.workflow_approvals import (
    NOTE_CONTROL_TEXT,
    NOTE_LONG_TEXT,
    NOTE_TYPE_TEXT,
    AlreadyDecided,
    ApprovalExpired,
    ApprovalNotFound,
    DecisionNotForKind,
    check_note,
    decide,
)

router = APIRouter(prefix="/api/workflow-approvals", tags=["workflow-approvals"])

LIST_MAX = 200
STATUSES = ("waiting", "approved", "rejected", "expired")
STATUS_ALL = "all"
# An approval id is a uuid4 string; anything else cannot name a row. Always
# `fullmatch`: `$` would also match before a trailing newline.
ID_RE = re.compile(r"[0-9a-f-]{1,36}")
# The body of a decision: an input's answer (``step_input.ANSWER_MAX``, 20,000
# code points) and a note (``NOTE_MAX``, 2,000), each up to four UTF-8 bytes
# a code point as a browser's JSON.stringify sends them (88,000 bytes), plus
# the keys and the decision. 16 KB refused a valid answer.
BODY_MAX = 96 * 1024
DECISIONS = ("approve", "reject", "answer")
_BODY_KEYS = {"decision", "note", "answer"}

# The fixed answers. A refusal names the field and the rule, never a value.
STATUS_REFUSED = "status must be waiting, approved, rejected, expired or all"
NOT_FOUND = "Approval not found"
TOO_LARGE = "The request body is larger than 96 KB"
BODY_REFUSED = "The body must be a JSON object"
KEYS_REFUSED = (
    "The body must hold decision and, optionally, note and answer, and nothing else"
)
DECISION_REFUSED = "decision must be approve, reject or answer"
NOTE_TYPE_REFUSED = NOTE_TYPE_TEXT
NOTE_LONG_REFUSED = NOTE_LONG_TEXT
NOTE_CONTROL_REFUSED = NOTE_CONTROL_TEXT
ALREADY_DECIDED = "This approval was already decided."
EXPIRED = "This approval has expired."
# The same refusals for an input step: the person was asked a question, not
# for an approval.
INPUT_ALREADY_DECIDED = "This request was already answered or declined."
INPUT_EXPIRED = "This request has expired."


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=NOT_FOUND)


async def names_for(session, rows: list[WorkflowApproval]) -> tuple[dict[str, str], dict[str, str]]:
    """The run's workflow name and the item's title for each row, read in two
    statements for the whole list (at most ``LIST_MAX`` ids each, below every
    database's ``IN`` limit). A run or item that is gone answers no name."""
    run_ids = sorted({r.workflow_run_id for r in rows})
    item_ids = sorted({r.item_run_id for r in rows if r.item_run_id})
    workflow_names: dict[str, str] = {}
    item_titles: dict[str, str] = {}
    if run_ids:
        result = await session.execute(
            select(WorkflowRun.id, WorkflowRun.workflow_name)
            .where(WorkflowRun.id.in_(run_ids))
        )
        workflow_names = {run_id: name for run_id, name in result}
    if item_ids:
        result = await session.execute(
            select(WorkflowItemRun.id, WorkflowItemRun.title)
            .where(WorkflowItemRun.id.in_(item_ids))
        )
        item_titles = {item_id: title for item_id, title in result}
    return workflow_names, item_titles


def _answer(row: WorkflowApproval, names: tuple[dict[str, str], dict[str, str]],
            *, with_text: bool) -> dict[str, Any]:
    workflow_names, item_titles = names
    return {
        **row.to_dict(with_text=with_text),
        "workflow_name": workflow_names.get(row.workflow_run_id),
        "item_title": item_titles.get(row.item_run_id) if row.item_run_id else None,
    }


async def _one(approval_id: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_workflow_approval(session, approval_id)
        if row is None:
            raise _not_found()
        return _answer(row, await names_for(session, [row]), with_text=True)


@router.get("", dependencies=[Depends(require_admin)])
async def list_approvals(request: Request) -> list[dict[str, Any]]:
    """Approvals of one status (default ``waiting``) or ``all``, newest
    first, at most 200, without text or note."""
    # Read by hand, so a refused value is one fixed text and never echoed.
    wanted = request.query_params.get("status", "waiting")
    if wanted != STATUS_ALL and wanted not in STATUSES:
        raise HTTPException(status_code=422, detail=STATUS_REFUSED)
    async with SessionLocal() as session:
        rows = await list_workflow_approvals(
            session, status=None if wanted == STATUS_ALL else wanted, limit=LIST_MAX,
        )
        names = await names_for(session, rows)
    return [_answer(row, names, with_text=False) for row in rows]


@router.get("/{approval_id}", dependencies=[Depends(require_admin)])
async def get_approval(approval_id: str) -> dict[str, Any]:
    """One approval with ``text`` (what the approver reads) and ``note``."""
    if not ID_RE.fullmatch(approval_id):
        raise _not_found()
    return await _one(approval_id)


async def read_decision_body(request: Request) -> tuple[str, str | None, str | None]:
    """The body's decision, note and answer, or the one refusal for the
    first rule it breaks. Every text is fixed: nothing of the body goes back.

    In this order: 413 over ``BODY_MAX`` bytes; 422 not a JSON object, keys,
    the decision verb, the note, the answer (required with ``answer``, else
    refused). Whether the verb fits the item's kind is ``decide``'s.
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > BODY_MAX:
            raise HTTPException(status_code=413, detail=TOO_LARGE)
        chunks.append(chunk)
    try:
        data = json.loads(b"".join(chunks))
    except (ValueError, RecursionError):
        # ValueError covers JSONDecodeError and a body that is not UTF-8.
        raise HTTPException(status_code=422, detail=BODY_REFUSED) from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail=BODY_REFUSED)
    if "decision" not in data or not set(data) <= _BODY_KEYS:
        raise HTTPException(status_code=422, detail=KEYS_REFUSED)
    decision = data["decision"]
    if not isinstance(decision, str) or decision not in DECISIONS:
        raise HTTPException(status_code=422, detail=DECISION_REFUSED)
    try:
        note = check_note(data.get("note"))
        answer = data.get("answer")
        if decision == "answer":
            answer = check_answer(answer)
        elif answer is not None:
            raise ValueError(ANSWER_NOT_ALLOWED_TEXT)
    except ValueError as e:
        # check_note's and check_answer's texts are fixed (NOTE_*_TEXT,
        # ANSWER_*_TEXT): they name the rule only.
        raise HTTPException(status_code=422, detail=str(e)) from None
    return decision, note, answer


async def decide_or_refuse(approval_id: str, decision: str, note: str | None,
                           answer: str | None) -> None:
    """``workflow_approvals.decide`` as the calling person, its refusals as
    HTTP answers: 404 unknown, 422 a decision that does not fit the kind,
    409 expired or already decided (worded for the kind of the step)."""
    try:
        await decide(approval_id, decision, current_principal.get(), note,
                     answer=answer)
    except ApprovalNotFound:
        raise _not_found() from None
    except DecisionNotForKind as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    except ApprovalExpired as e:
        detail = INPUT_EXPIRED if e.kind == INPUT_KIND else EXPIRED
        raise HTTPException(status_code=409, detail=detail) from None
    except AlreadyDecided as e:
        detail = INPUT_ALREADY_DECIDED if e.kind == INPUT_KIND else ALREADY_DECIDED
        raise HTTPException(status_code=409, detail=detail) from None


@router.post("/{approval_id}/decision", dependencies=[Depends(require_admin)])
async def decide_approval(approval_id: str, request: Request) -> dict[str, Any]:
    """Approve, reject or (an input step) answer a waiting item as the
    calling admin.

    404 for an unknown id; 422 for a decision that does not fit the kind;
    409 when it was already decided, or has expired (also when its
    ``expires_at`` passed before this decision: it is expired right here, as
    the daily pass would). Answers the approval with text.
    """
    if not ID_RE.fullmatch(approval_id):
        raise _not_found()
    decision, note, answer = await read_decision_body(request)
    await decide_or_refuse(approval_id, decision, note, answer)
    return await _one(approval_id)
