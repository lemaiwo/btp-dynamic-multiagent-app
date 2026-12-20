"""The inbox: workflow items that wait for a person, for approvers.

A workflow step of kind ``approval`` (approve / reject) or ``input`` (a
question to answer / decline) waits in ``workflow_approvals``
(``agents/workflow_approvals.py``). The admin UIs decide them through
``/admin/api/workflow-approvals``; this router is the same for people who
decide but are not admins: the ``Agent Approver`` role (scope ``approver``)
or the admin scope, as a signed-in user (``auth.require_approver``, on every
route). Every approver sees and decides every waiting item: there is no
per-step assignment (the design's decision), so the role reads the waiting
text of every workflow that has such a step.

* ``GET  /inbox`` -- a 307 to the SAPUI5 app ``/ui5inbox/`` (``ui5-inbox/``;
  ``?item=<id>`` to ``/ui5inbox/#/items/<id>``).
* ``GET  /inbox/api/me`` -- ``{principal, admin}``.
* ``GET  /inbox/api/count`` -- ``{waiting: n}`` (the web chat's badge).
* ``GET  /inbox/api/items?status=waiting|decided|all`` -- both kinds, newest
  first, at most 200, without text, note or answer.
* ``GET  /inbox/api/items/{id}`` -- one item with ``text``, ``question``
  (an input step's, else null), ``note`` and ``answer``.
* ``POST /inbox/api/items/{id}/decision`` -- exactly ``{decision, note?,
  answer?}``; the admin route's refusals in its order, through the same
  helpers and the one decide path (``workflow_approval_routes``).

An item answers fewer keys than the admin route's (no run, step or workflow
ids): an approver needs what to decide, not where it sits in the run.

The decider is ``current_principal`` (bound by the middleware from the
validated token), never anything of the request; so is ``decided_by_name``
(``auth.display_name`` of the token's claims, null without one). The text, the question and
the answer are model, SAP and people's output: a client renders them as
text, never as HTML. The app's Origin check (``app.py``) covers
``/inbox/api``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from agents.access import is_admin
from agents.auth import current_claims, current_principal, require_approver
from agents.db import (
    APPROVAL_DECIDED,
    APPROVAL_WAITING,
    SessionLocal,
    WorkflowApproval,
    count_waiting_workflow_approvals,
    get_workflow_approval,
    list_workflow_approvals,
)
from agents.workflow_approval_routes import (
    ID_RE,
    LIST_MAX,
    NOT_FOUND,
    decide_or_refuse,
    names_for,
    read_decision_body,
)
from agents.workflow_approvals import question_of

router = APIRouter(prefix="/inbox/api", tags=["inbox"],
                   dependencies=[Depends(require_approver)])
page_router = APIRouter(tags=["inbox"])

UI5_INBOX = "/ui5inbox/"
STATUS_WAITING = "waiting"
STATUS_DECIDED = "decided"
STATUS_ALL = "all"
STATUS_REFUSED = "status must be waiting, decided or all"
LOCAL_PRINCIPAL = "local-dev"


@page_router.get("/inbox", include_in_schema=False,
                 dependencies=[Depends(require_approver)])
@page_router.get("/inbox/", include_in_schema=False,
                 dependencies=[Depends(require_approver)])
async def inbox_page(request: Request) -> RedirectResponse:
    """``/inbox`` stays the address people use (the web chat's link, a link
    in a mail); the inbox itself is the SAPUI5 app at ``/ui5inbox/``.

    The Location is relative, so the browser stays on the approuter's host.
    ``?item=<id>`` becomes the app's deep link only when it is exactly one
    id of the API's form (``ID_RE``): nothing else of the query is carried
    over or echoed, so the redirect cannot be pointed anywhere else.
    """
    items = request.query_params.getlist("item")
    if len(items) == 1 and ID_RE.fullmatch(items[0]):
        return RedirectResponse(f"{UI5_INBOX}#/items/{items[0]}", status_code=307)
    return RedirectResponse(UI5_INBOX, status_code=307)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=NOT_FOUND)


def _item(row: WorkflowApproval, names: tuple[dict[str, str], dict[str, str]],
          *, with_text: bool) -> dict[str, Any]:
    workflow_names, item_titles = names
    base = row.to_dict(with_text=with_text)
    out: dict[str, Any] = {
        "id": base["id"],
        "kind": base["kind"],
        "title": base["title"],
        "workflow_name": workflow_names.get(row.workflow_run_id),
        "item_title": item_titles.get(row.item_run_id) if row.item_run_id else None,
        "status": base["status"],
        "created_at": base["created_at"],
        "expires_at": base["expires_at"],
        "decided_by": base["decided_by"],
        "decided_by_name": base["decided_by_name"],
        "decided_at": base["decided_at"],
        "resume_status": base["resume_status"],
    }
    if with_text:
        out["text"] = base["text"]
        out["question"] = question_of(row)
        out["note"] = base["note"]
        out["answer"] = base["answer"]
    return out


async def _one(approval_id: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_workflow_approval(session, approval_id)
        if row is None:
            raise _not_found()
        return _item(row, await names_for(session, [row]), with_text=True)


@router.get("/me")
async def me() -> dict[str, Any]:
    """Who is deciding, and whether the admin UIs are open to them."""
    return {
        "principal": current_principal.get() or LOCAL_PRINCIPAL,
        "admin": is_admin(current_claims.get()),
    }


@router.get("/count")
async def count() -> dict[str, int]:
    """How many items of either kind wait (the web chat's Inbox badge)."""
    async with SessionLocal() as session:
        return {"waiting": await count_waiting_workflow_approvals(session)}


@router.get("/items")
async def list_items(request: Request) -> list[dict[str, Any]]:
    """Items that wait (default), that were decided, or all; newest first,
    at most 200, without text, note or answer."""
    # Read by hand, so a refused value is one fixed text and never echoed.
    wanted = request.query_params.get("status", STATUS_WAITING)
    if wanted == STATUS_WAITING:
        kwargs: dict[str, Any] = {"status": APPROVAL_WAITING}
    elif wanted == STATUS_DECIDED:
        kwargs = {"statuses": APPROVAL_DECIDED}
    elif wanted == STATUS_ALL:
        kwargs = {}
    else:
        raise HTTPException(status_code=422, detail=STATUS_REFUSED)
    async with SessionLocal() as session:
        rows = await list_workflow_approvals(session, limit=LIST_MAX, **kwargs)
        names = await names_for(session, rows)
    return [_item(row, names, with_text=False) for row in rows]


@router.get("/items/{approval_id}")
async def get_item(approval_id: str) -> dict[str, Any]:
    """One item with ``text``, ``question``, ``note`` and ``answer``."""
    if not ID_RE.fullmatch(approval_id):
        raise _not_found()
    return await _one(approval_id)


@router.post("/items/{approval_id}/decision")
async def decide_item(approval_id: str, request: Request) -> dict[str, Any]:
    """Approve or reject an approval, answer or decline an input step.

    404 unknown id, 413 / 422 a refused body, 422 a decision that does not
    fit the kind, 409 already decided or expired. Answers the item as
    ``GET /items/{id}`` does.
    """
    if not ID_RE.fullmatch(approval_id):
        raise _not_found()
    decision, note, answer = await read_decision_body(request)
    await decide_or_refuse(approval_id, decision, note, answer)
    return await _one(approval_id)
