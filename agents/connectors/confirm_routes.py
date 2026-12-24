"""HTTP routes of the connector confirmation cards (``/chat/api``):

- ``GET /conversations/{cid}/confirmations/{confirmation_id}`` -> the Card.
- ``POST /conversations/{cid}/confirmations/{confirmation_id}`` with exactly
  ``{"decision": "confirm" | "decline", "digest": <string>}`` -> 200 the Card
  as it is after the decision (also when the execution failed: the decision
  was taken).

Refusals of the decision, in this order: 403 ``A signed-in user is required``
(a client token, or one naming no user: a decision is a person's); 404 ``No
such confirmation`` (an id not ``[0-9a-f-]{1,36}``, another user's or another
conversation's request, a team channel's), before the body is read; 413
``The request body is larger than 4 KB``; 422 ``The body must hold decision
and digest, and nothing else`` (not JSON, not an object, a key missing or
another key, a digest that is no string), ``decision must be confirm or
decline``; 409 ``This request has expired.``, ``This request was already
decided.``, ``This request changed: reload it.``, ``This request can no
longer be sent.`` (the entry no longer allows it; recorded ``failed``).
Nothing of the body is echoed, and nothing in it can change what is sent:
the request is executed from the stored row.

Both routes answer 404 while ``CHAT_CONNECTORS`` is exactly ``0``. The
state-changing route is covered by the app middleware's Origin check, like
all of ``/chat/api``. Request handling only; the rules are
``agents.connectors.confirmations``.
"""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from agents.access import caller_is_developer
from agents.auth import require_user
from agents.connectors import confirmations as cf
from agents.db import SessionLocal
from agents.webchat.channels_store import signed_in
from agents.webchat.store import caller

BODY_MAX = 4096
SIGNED_IN_REQUIRED = "A signed-in user is required"
TOO_LARGE = "The request body is larger than 4 KB"
KEYS_REFUSED = "The body must hold decision and digest, and nothing else"
DECISION_REFUSED = "decision must be confirm or decline"
_KEYS = frozenset({"decision", "digest"})

router = APIRouter(prefix="/chat/api", tags=["webchat"], dependencies=[Depends(require_user)])


def connectors_on() -> bool:
    """The connector library is on unless ``CHAT_CONNECTORS`` is exactly ``0``."""
    return os.environ.get("CHAT_CONNECTORS") != "0"


def _refused(refused: cf.ConfirmationRefused) -> HTTPException:
    return HTTPException(status_code=refused.status, detail=refused.detail)


def _guard() -> None:
    if not connectors_on():
        raise HTTPException(status_code=404, detail=cf.NOT_FOUND)


async def _read_body(request: Request) -> tuple[str, str]:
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
        raise HTTPException(status_code=422, detail=KEYS_REFUSED) from None
    if not isinstance(data, dict) or set(data) != _KEYS or not isinstance(data["digest"], str):
        raise HTTPException(status_code=422, detail=KEYS_REFUSED)
    decision = data["decision"]
    if not isinstance(decision, str) or decision not in cf.DECISIONS:
        raise HTTPException(status_code=422, detail=DECISION_REFUSED)
    return decision, data["digest"]


@router.get("/conversations/{cid}/confirmations/{confirmation_id}")
async def get_confirmation(cid: str, confirmation_id: str) -> dict[str, Any]:
    _guard()
    async with SessionLocal() as db:
        try:
            return await cf.get_card(db, principal=caller(), conversation_id=cid,
                                     confirmation_id=confirmation_id)
        except cf.ConfirmationRefused as refused:
            raise _refused(refused) from None


@router.post("/conversations/{cid}/confirmations/{confirmation_id}")
async def decide_confirmation(cid: str, confirmation_id: str, request: Request,
                              claims: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    _guard()
    if not signed_in(claims):
        raise HTTPException(status_code=403, detail=SIGNED_IN_REQUIRED)
    principal = caller()
    async with SessionLocal() as db:
        try:
            await cf.check_owned(db, principal=principal, conversation_id=cid,
                                 confirmation_id=confirmation_id)
        except cf.ConfirmationRefused as refused:
            raise _refused(refused) from None
    decision, digest = await _read_body(request)
    async with SessionLocal() as db:
        try:
            return await cf.decide(db, principal=principal, conversation_id=cid,
                                   confirmation_id=confirmation_id, decision=decision,
                                   digest=digest, advanced=caller_is_developer())
        except cf.ConfirmationRefused as refused:
            raise _refused(refused) from None
