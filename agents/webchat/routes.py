"""HTTP routes of the web chat: the page at ``GET /`` (``GET /chat`` redirects
there) and ``/chat/api/...``.

Every route is behind ``require_user`` and owner-scoped by the caller's
principal (``store.caller``): a conversation or file of another user is a
404, never a 403. Errors are ``{"detail": "<fixed text>"}``; a refused
request body is the app's 422 without the input
(``agents/validation_errors.py``). This module holds request handling only:
persistence is ``store``, the run is ``run``, the form is ``uploads``.

State-changing requests under ``/chat/api`` are covered by the app
middleware's Origin check (``app.py``), as ``/admin`` is.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

from agents.access import BASIC, TIERS, caller_is_developer, is_approver
from agents.auth import current_claims, current_principal, require_user
from agents.connectors import signin as connector_signin
from agents.connectors import user_routes as connector_routes
from agents.db import SessionLocal
from agents.multipart_form import FormRefused
from agents.webchat import (
    channels_store,
    context,
    memory_store,
    preview,
    run,
    store,
    uploads,
    user_agents,
)
from agents.webchat.dashboard_routes import dashboards_enabled
from agents.webchat.routines import MAX_ROUTINES, routines_enabled

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat/api", tags=["webchat"], dependencies=[Depends(require_user)])
page_router = APIRouter(tags=["webchat"])

TEMPLATE_DIR = Path(__file__).resolve().parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

APP_NAME = "SAP BTP Multi-Agent"
UPLOAD_TIMEOUT_SECONDS = 60.0
INLINE_TYPES = frozenset({uploads.PNG, uploads.JPEG, uploads.PDF})

NOT_FOUND = "No such conversation"
FILE_NOT_FOUND = "No such file"
RUNNING = "a run is in progress"
NOT_RUNNING = "not_running"
UNKNOWN_MODEL = "Unknown model"
BAD_BEFORE = "before must be a timestamp with a time zone"
FULL = "The conversation has reached its message limit"
UPLOAD_TIMEOUT = "The request body was not received in time"
UNKNOWN_AGENT = "Unknown agent"
ADVANCED_FORBIDDEN = "Advanced access needs the developer role"
BAD_EXCLUDED = 'The body must be exactly {"excluded": true} or {"excluded": false}'


class ConversationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=1000)
    model: str | None = Field(default=None, max_length=128)
    agent_ref: str | None = Field(default=None, max_length=80)
    access: Literal["basic", "advanced"] | None = None


@page_router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_user)])
async def chat_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "webchat.html")


@page_router.get("/chat", include_in_schema=False, dependencies=[Depends(require_user)])
@page_router.get("/chat/", include_in_schema=False, dependencies=[Depends(require_user)])
async def old_chat_page() -> RedirectResponse:
    """The page's old address: bookmarks and invite links of earlier
    versions. The Location is relative and fixed, so nothing of the request
    is carried over or echoed; the browser keeps the ``#/...`` fragment
    across the redirect, so ``/chat#/join/<token>`` still joins."""
    return RedirectResponse("/", status_code=307)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=NOT_FOUND)


async def _owned(cid: str, principal: str) -> Any:
    async with SessionLocal() as db:
        conv = await store.get_conversation(db, cid, principal)
    if conv is None:
        raise _not_found()
    return conv


async def _checked_model(name: str | None) -> str | None:
    """The model id as stored (``None`` = the default); 422 when unknown."""
    if name is None:
        return None
    try:
        await run.catalog.check(name)
    except run.UnknownModel:
        raise HTTPException(status_code=422, detail=UNKNOWN_MODEL) from None
    return name


async def _checked_agent_ref(principal: str, ref: str | None,
                             access: str = BASIC) -> str | None:
    """The ref as stored when the caller may use it now in a conversation
    of ``access``; 422 otherwise (an advanced agent does not exist for a
    basic conversation)."""
    target = await user_agents.resolve_agent_ref(principal, ref, access)
    if isinstance(target, str):
        raise HTTPException(status_code=422, detail=UNKNOWN_AGENT)
    return ref


def _checked_access(access: str | None) -> str:
    """The access as stored; 403 for ``advanced`` without the developer or
    the admin role (the fixed text names the developer role only)."""
    value = access or BASIC
    if value != BASIC and not caller_is_developer():
        raise HTTPException(status_code=403, detail=ADVANCED_FORBIDDEN)
    return value


async def _out(db: Any, conv: Any, principal: str) -> dict[str, Any]:
    names = await user_agents.display_names(db, principal, [conv.agent_ref])
    return store.conversation_out(conv, names.get(conv.agent_ref))


async def _record_known_user() -> None:
    """Team channels: the signed-in caller becomes a known user (name,
    e-mail and advanced access from the validated claims), so a channel
    owner can find and add them. Never fails ``/me``: logged by class."""
    try:
        async with SessionLocal() as db:
            await channels_store.record_caller(db, store.caller(), current_claims.get())
    except Exception as exc:  # noqa: BLE001 - a side effect of /me
        logger.warning("webchat: the known user could not be recorded (%s)",
                       type(exc).__name__)


@router.get("/me")
async def me() -> dict[str, Any]:
    await _record_known_user()
    return {
        "principal": current_principal.get() or store.LOCAL_PRINCIPAL,
        "models": await run.catalog.listing(),
        "limits": {
            "max_file_bytes": uploads.MAX_FILE_BYTES,
            "max_files": uploads.MAX_FILES,
            "media_types": list(uploads.MEDIA_TYPES),
        },
        "app_name": APP_NAME,
        "developer": caller_is_developer(),
        "access_default": BASIC,
        "tiers": list(TIERS),
        "routines": routines_enabled(),
        "max_routines": MAX_ROUTINES,
        # The inbox link (agents/inbox_routes.py): approver or admin.
        "approver": is_approver(current_claims.get()),
        # Team channels (agents/webchat/channel_routes.py).
        "channels": True,
        # Agent memory (agents/webchat/memory_routes.py).
        "memory": memory_store.memory_enabled_feature(),
        # The connector library (agents/connectors/user_routes.py).
        "connectors": connector_signin.connectors_enabled(),
        # Saved dashboards (agents/webchat/dashboard_routes.py).
        "dashboards": dashboards_enabled(),
    }


def _before(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=BAD_BEFORE) from None
    if stamp.tzinfo is None:
        raise HTTPException(status_code=422, detail=BAD_BEFORE)
    return stamp.astimezone(timezone.utc)


@router.get("/conversations")
async def list_conversations(
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=store.DEFAULT_LIST, ge=1, le=store.MAX_LIST),
    before: str | None = Query(default=None, max_length=64),
) -> list[dict[str, Any]]:
    principal = store.caller()
    cutoff = _before(before)
    async with SessionLocal() as db:
        rows = await store.list_conversations(db, principal, q=(q or "").strip() or None,
                                              limit=limit, before=cutoff)
        names = await user_agents.display_names(db, principal, [c.agent_ref for c in rows])
    return [
        {k: v for k, v in store.conversation_out(c, names.get(c.agent_ref)).items()
         if k != "model"}
        for c in rows
    ]


@router.post("/conversations", status_code=201)
async def create_conversation(body: ConversationIn) -> dict[str, Any]:
    principal = store.caller()
    access = _checked_access(body.access)
    model = await _checked_model(body.model)
    agent_ref = await _checked_agent_ref(principal, body.agent_ref, access)
    async with SessionLocal() as db:
        conv = await store.create_conversation(db, principal, title=body.title, model=model,
                                               agent_ref=agent_ref, access=access)
        return await _out(db, conv, principal)


@router.get("/conversations/{cid}")
async def get_conversation(cid: str) -> dict[str, Any]:
    principal = store.caller()
    async with SessionLocal() as db:
        conv = await store.get_conversation(db, cid, principal)
        if conv is None:
            raise _not_found()
        names = await user_agents.display_names(db, principal, [conv.agent_ref])
        return await store.conversation_detail(db, conv, names.get(conv.agent_ref))


@router.patch("/conversations/{cid}")
async def patch_conversation(cid: str, body: ConversationIn) -> dict[str, Any]:
    principal = store.caller()
    sent = body.model_fields_set
    access_sent = "access" in sent
    access = _checked_access(body.access) if access_sent else None
    model = await _checked_model(body.model) if "model" in sent else None
    current = await _owned(cid, principal)
    effective = access if access is not None else (current.access or BASIC)
    if "agent_ref" in sent:
        agent_ref = await _checked_agent_ref(principal, body.agent_ref, effective)
    elif access_sent and current.agent_ref is not None and isinstance(
        await user_agents.resolve_agent_ref(principal, current.agent_ref, effective), str
    ):
        # Switched to an access the picked agent does not exist in: the
        # conversation falls back to the orchestrator (as when the agent is
        # deleted) rather than keeping a ref no turn could run.
        agent_ref = None
    else:
        agent_ref = store.KEEP
    async with SessionLocal() as db:
        conv = await store.get_conversation(db, cid, principal)
        if conv is None:
            raise _not_found()
        conv = await store.update_conversation(
            db, conv,
            title=body.title if "title" in sent and body.title is not None else None,
            model=model, clear_model="model" in sent and body.model is None,
            agent_ref=agent_ref,
            access=access if access is not None else store.KEEP,
        )
        return await _out(db, conv, principal)


@router.delete("/conversations/{cid}", status_code=204)
async def delete_conversation(cid: str) -> Response:
    principal = store.caller()
    conv = await _owned(cid, principal)
    async with SessionLocal() as db:
        deleted = await store.delete_conversation(db, conv.id, principal)
    if not deleted:
        raise HTTPException(status_code=409, detail=RUNNING)
    return Response(status_code=204)


async def _release(cid: str) -> None:
    async with SessionLocal() as db:
        await store.release_run(db, cid)


@router.post("/conversations/{cid}/messages")
async def post_message(cid: str, request: Request) -> Response:
    principal = store.caller()
    conv = await _owned(cid, principal)
    access = conv.access or BASIC
    # Every turn: the role may have been taken away since the switch.
    if access != BASIC and not caller_is_developer():
        return JSONResponse(status_code=403, content={"detail": ADVANCED_FORBIDDEN})
    async with SessionLocal() as db:
        if not await store.claim_run(db, conv.id, principal):
            return JSONResponse(status_code=409, content={"detail": RUNNING})
    started = False
    try:
        try:
            async with asyncio.timeout(UPLOAD_TIMEOUT_SECONDS):
                form = await uploads.read_chat_form(request)
        except FormRefused as refused:
            raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        except TimeoutError:
            raise HTTPException(status_code=408, detail=UPLOAD_TIMEOUT) from None
        # The model of this turn: the form's, else the conversation's, both
        # checked before anything is stored (422 when no longer offered).
        picked = await _checked_model(form.model)
        model_name = await run.catalog.check(picked or conv.model_name)
        async with SessionLocal() as db:
            if await store.message_count(db, conv.id) + 2 > store.MAX_MESSAGES:
                raise HTTPException(status_code=422, detail=FULL)
            if picked is not None and picked != conv.model_name:
                conv = await store.update_conversation(db, conv, model=picked)
            data, start_event = await run.prepare_turn(
                db, conv, principal=principal, text=form.text, uploads=form.uploads,
                model_name=model_name, access=access,
                title=store.title_from(form.text) if conv.title == store.DEFAULT_TITLE else None,
            )
        turn, queue = run.start_turn(data, start_event)
        started = True
    except run.UnknownModel:
        # The conversation's stored model is no longer offered.
        raise HTTPException(status_code=422, detail=UNKNOWN_MODEL) from None
    finally:
        if not started:
            await _release(conv.id)
    return StreamingResponse(run.sse(turn, queue), media_type="text/event-stream",
                             headers=run.SSE_HEADERS)


@router.post("/conversations/{cid}/cancel")
async def cancel(cid: str) -> dict[str, bool]:
    principal = store.caller()
    conv = await _owned(cid, principal)
    return {"canceled": run.cancel_turn(conv.id)}


@router.get("/conversations/{cid}/stream")
async def reattach(cid: str) -> Response:
    principal = store.caller()
    conv = await _owned(cid, principal)
    turn = run.live_turn(conv.id)
    if turn is None:
        return JSONResponse(status_code=409, content={"detail": NOT_RUNNING})
    queue = turn.subscribe()
    return StreamingResponse(run.sse(turn, queue), media_type="text/event-stream",
                             headers=run.SSE_HEADERS)


@router.get("/conversations/{cid}/context")
async def get_context(cid: str) -> dict[str, Any]:
    """What the agent gets on the next turn (``agents/webchat/context.py``)."""
    principal = store.caller()
    conv = await _owned(cid, principal)
    return await context.describe(conv, principal, current_claims.get())


@router.post("/conversations/{cid}/context/attachments/{fid}")
async def set_attachment(cid: str, fid: str, request: Request) -> dict[str, Any]:
    """Take an upload out of the stored history or put it back. The body is
    read raw so a refusal is one fixed text that echoes nothing."""
    principal = store.caller()
    conv = await _owned(cid, principal)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not (isinstance(body, dict) and set(body) == {"excluded"}
            and isinstance(body["excluded"], bool)):
        raise HTTPException(status_code=422, detail=BAD_EXCLUDED)
    try:
        return await context.set_attachment_excluded(conv, fid, body["excluded"])
    except context.ContextError as refused:
        raise HTTPException(status_code=refused.status, detail=refused.detail) from None


@router.get("/files/{fid}")
async def download(fid: str, inline: int = Query(default=0, ge=0, le=1)) -> Response:
    principal = store.caller()
    async with SessionLocal() as db:
        row = await store.get_file(db, fid, principal)
    if row is None:
        raise HTTPException(status_code=404, detail=FILE_NOT_FOUND)
    disposition = "inline" if inline and row.media_type in INLINE_TYPES else "attachment"
    return Response(
        content=row.data,
        media_type=row.media_type,
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(row.name, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/files/{fid}/preview")
async def file_preview(fid: str) -> Response:
    """The viewer's preview of a file (``agents/webchat/preview.py``): parsed
    in a worker thread, never stored, never cached by the browser."""
    principal = store.caller()
    async with SessionLocal() as db:
        row = await store.get_file(db, fid, principal)
    if row is None:
        raise HTTPException(status_code=404, detail=FILE_NOT_FOUND)
    return await preview_response(row)


async def preview_response(row: Any, inline_url: str | None = None) -> JSONResponse:
    """The preview answer of a stored file (also a team channel's, whose
    ``inline_url`` replaces the chat download of an ``inline`` preview)."""
    no_store = {"Cache-Control": "private, no-store"}
    try:
        body = await asyncio.to_thread(preview.build_preview, row.media_type, row.name,
                                       row.data, row.id)
    except preview.PreviewError as refused:
        return JSONResponse(status_code=refused.status, content={"detail": refused.detail},
                            headers=no_store)
    if inline_url is not None and body.get("kind") == "inline":
        body = {**body, "url": inline_url}
    return JSONResponse(content=body, headers=no_store)


# /chat/api/my/connectors (the connector library).
router.include_router(connector_routes.router)
