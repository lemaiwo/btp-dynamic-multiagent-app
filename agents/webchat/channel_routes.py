"""HTTP routes of team channels: ``/chat/api/channels...`` and the known-user
search ``/chat/api/users`` (design 2026-12-20).

Every route is behind ``require_user`` and for signed-in users only
(``auth.is_user_token``; a client token is a 403). Everything else is
member-scoped: a channel the caller is not a member of is a 404, and so is an
owner action of a member, never a 403, so a channel's existence does not
leak. Refusals are ``{"detail": "<fixed text>"}``; a refused body is the
app's 422 without the input (``agents/validation_errors.py``).
State-changing requests under ``/chat/api`` are covered by the app
middleware's Origin check (``app.py``).

This module holds request handling only; persistence and the membership
rules are ``channels_store`` and ``channel_queue``, the mentions, the
confirmation and the live stream ``channel_runner``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from agents.access import caller_is_developer
from agents.auth import current_claims, require_user
from agents.db import SessionLocal
from agents.multipart_form import FormRefused
from agents.text_units import utf16_units
from agents.webchat import channel_live as live
from agents.webchat import channel_queue as cq
from agents.webchat import channel_runner, run, store, uploads
from agents.webchat import channels_store as cs
from agents.webchat.routes import (
    FILE_NOT_FOUND,
    INLINE_TYPES,
    UPLOAD_TIMEOUT,
    UPLOAD_TIMEOUT_SECONDS,
    preview_response,
)

logger = logging.getLogger(__name__)

SIGNED_IN_REQUIRED = "A signed-in user is required"
EMPTY_NAME = "name must not be empty"
NAME_MAX = store.MAX_TITLE_CHARS
NAME_TOO_LONG = f"name must be at most {NAME_MAX} characters"
BAD_QUERY = (f"q must be {cs.SEARCH_MIN} to {cs.SEARCH_MAX} characters")
AFTER_OR_BEFORE = "give after or before, not both"


def require_signed_in(claims: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """A channel is between people: a client-credentials token, or one
    naming no user, is refused (no validator: local development passes)."""
    if not cs.signed_in(claims):
        raise HTTPException(status_code=403, detail=SIGNED_IN_REQUIRED)
    return claims


router = APIRouter(prefix="/chat/api", tags=["webchat"],
                   dependencies=[Depends(require_signed_in)])


class NameIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=1000)


class PrincipalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    principal: str = Field(max_length=255)


class AgentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=64)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run: StrictBool


class ReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position: StrictInt = Field(ge=0)


class TokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(max_length=cs.MAX_TOKEN_CHARS)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=cs.NOT_FOUND)


def _refused(refused: cs.ChannelRefused) -> HTTPException:
    return HTTPException(status_code=refused.status, detail=refused.detail)


def _name(value: str) -> str:
    """The name made one line, refused (never cut) when it is blank or longer
    than :data:`NAME_MAX` UTF-16 code units once made one line: the column
    is ``String(120)``, and HANA's NVARCHAR counts a character outside the
    BMP as two (``agents/text_units.py``)."""
    name = store.one_line(value, len(value))
    if not name:
        raise HTTPException(status_code=422, detail=EMPTY_NAME)
    if utf16_units(name) > NAME_MAX:
        raise HTTPException(status_code=422, detail=NAME_TOO_LONG)
    return name


async def _member(cid: str, principal: str, *, owner: bool = False) -> str:
    """The caller's role in the channel; 404 when they are not a member (or
    not its owner, when ``owner``)."""
    async with SessionLocal() as db:
        member = await cs.membership(db, cid, principal)
    if member is None or (owner and member.role != cs.OWNER):
        raise _not_found()
    return member.role


async def _detail(cid: str, principal: str) -> dict[str, Any]:
    async with SessionLocal() as db:
        member = await cs.membership(db, cid, principal)
        conv = await cs.get_channel(db, cid) if member is not None else None
        if conv is None:
            raise _not_found()
        return await cs.channel_detail(db, conv, member.role)


async def _record_caller(principal: str) -> None:
    async with SessionLocal() as db:
        await cs.record_caller(db, principal, current_claims.get())


async def _refresh_caller(principal: str) -> None:
    """The caller's known-user row (its advanced flag above all) from the
    claims of this request, so a withdrawn developer role counts at once,
    not only at the next ``/me``. Logged by class, never fails the call."""
    try:
        await _record_caller(principal)
    except Exception as exc:  # noqa: BLE001 - a side effect of the call
        logger.warning("channels: the known user could not be refreshed (%s)",
                       type(exc).__name__)


# ---------------------------------------------------------------------------
# Known users
# ---------------------------------------------------------------------------
@router.get("/users")
async def search_users(q: str = Query(...)) -> list[dict[str, Any]]:
    """Known users matching ``q`` (3 to 100 characters after trimming), at
    most 10, never the caller: the whole list is never answered."""
    query = q.strip()
    if not cs.SEARCH_MIN <= len(query) <= cs.SEARCH_MAX:
        raise HTTPException(status_code=422, detail=BAD_QUERY)
    async with SessionLocal() as db:
        return await cs.search_known_users(db, query, exclude=store.caller())


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------
@router.get("/channels")
async def list_channels() -> list[dict[str, Any]]:
    async with SessionLocal() as db:
        return await cs.list_channels(db, store.caller())


@router.post("/channels", status_code=201)
async def create_channel(body: NameIn) -> dict[str, Any]:
    principal = store.caller()
    name = _name(body.name)
    # The owner's advanced access decides the channel's until others join.
    await _record_caller(principal)
    async with SessionLocal() as db:
        conv = await cs.create_channel(db, principal, name)
    return await _detail(conv.id, principal)


@router.post("/channels/join")
async def join_channel(body: TokenIn) -> dict[str, Any]:
    """Join by an invite token; 404 for a token no active invite has."""
    principal = store.caller()
    async with SessionLocal() as db:
        conv = await cs.channel_for_token(db, body.token)
    if conv is None:
        raise _not_found()
    await _record_caller(principal)
    async with SessionLocal() as db:
        try:
            await cs.join(db, conv.id, principal, token=body.token,
                          advanced=caller_is_developer())
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    return await _detail(conv.id, principal)


@router.get("/channels/{cid}")
async def get_channel(cid: str) -> dict[str, Any]:
    return await _detail(cid, store.caller())


@router.patch("/channels/{cid}")
async def rename_channel(cid: str, body: NameIn) -> dict[str, Any]:
    principal = store.caller()
    await _member(cid, principal, owner=True)
    name = _name(body.name)
    async with SessionLocal() as db:
        await cs.rename_channel(db, cid, name)
    return await _detail(cid, principal)


@router.delete("/channels/{cid}", status_code=204)
async def delete_channel(cid: str) -> Response:
    await _member(cid, store.caller(), owner=True)
    async with SessionLocal() as db:
        deleted = await cs.delete_channel(db, cid)
    if not deleted:
        raise HTTPException(status_code=409, detail=cs.RUNNING)
    live.close_channel(cid)
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------
@router.post("/channels/{cid}/members")
async def add_member(cid: str, body: PrincipalIn) -> dict[str, Any]:
    principal = store.caller()
    await _member(cid, principal, owner=True)
    async with SessionLocal() as db:
        try:
            await cs.add_member(db, cid, body.principal)
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    return await _detail(cid, principal)


# ``:path``: a principal may hold a ``/`` (it is the token's user name).
@router.delete("/channels/{cid}/members/{member:path}", status_code=204)
async def remove_member(cid: str, member: str) -> Response:
    await _member(cid, store.caller(), owner=True)
    async with SessionLocal() as db:
        try:
            await cs.remove_member(db, cid, member)
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    live.close_member(cid, member)
    return Response(status_code=204)


@router.post("/channels/{cid}/leave", status_code=204)
async def leave_channel(cid: str) -> Response:
    principal = store.caller()
    await _member(cid, principal)
    async with SessionLocal() as db:
        try:
            await cs.remove_member(db, cid, principal, leaving=True)
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    live.close_member(cid, principal)
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------
@router.post("/channels/{cid}/agents")
async def add_agent(cid: str, body: AgentIn) -> dict[str, Any]:
    principal = store.caller()
    await _member(cid, principal, owner=True)
    async with SessionLocal() as db:
        try:
            await cs.add_agent(db, cid, body.name, added_by=principal)
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    return await _detail(cid, principal)


@router.delete("/channels/{cid}/agents/{name}", status_code=204)
async def remove_agent(cid: str, name: str) -> Response:
    await _member(cid, store.caller(), owner=True)
    async with SessionLocal() as db:
        try:
            await cs.remove_agent(db, cid, name)
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Invite link
# ---------------------------------------------------------------------------
@router.post("/channels/{cid}/invite")
async def reset_invite(cid: str) -> dict[str, str]:
    """A new invite link; the old one stops working. The link is answered
    here only: the database holds its SHA-256."""
    principal = store.caller()
    await _member(cid, principal, owner=True)
    async with SessionLocal() as db:
        try:
            token = await cs.reset_invite(db, cid, principal)
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    return {"url": cs.invite_url(token)}


@router.delete("/channels/{cid}/invite", status_code=204)
async def revoke_invite(cid: str) -> Response:
    await _member(cid, store.caller(), owner=True)
    async with SessionLocal() as db:
        try:
            await cs.revoke_invite(db, cid)
        except cs.ChannelRefused as refused:
            raise _refused(refused) from None
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
@router.get("/channels/{cid}/messages")
async def list_messages(cid: str, after: int | None = Query(default=None, ge=0),
                        before: int | None = Query(default=None, ge=1),
                        ) -> list[dict[str, Any]]:
    """At most 200 messages, oldest first: the newest ones, those before
    position ``before`` (scrolling back) or those after ``after`` (catching
    up)."""
    await _member(cid, store.caller())
    if after is not None and before is not None:
        raise HTTPException(status_code=422, detail=AFTER_OR_BEFORE)
    async with SessionLocal() as db:
        return await cs.list_messages(db, cid, after=after, before=before)


@router.post("/channels/{cid}/messages", status_code=201)
async def post_message(cid: str, request: Request) -> dict[str, Any]:
    """A person's message (multipart ``text`` + ``files``, as the chat's):
    stored with its mentions, answered at once; the agents answer on the
    channel's stream."""
    principal = store.caller()
    await _member(cid, principal)
    await _refresh_caller(principal)
    try:
        async with asyncio.timeout(UPLOAD_TIMEOUT_SECONDS):
            form = await uploads.read_chat_form(request)
    except FormRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.detail) from None
    except TimeoutError:
        raise HTTPException(status_code=408, detail=UPLOAD_TIMEOUT) from None
    try:
        posted = await channel_runner.post(cid, principal, form.text, form.uploads)
    except cs.ChannelRefused as refused:
        raise _refused(refused) from None
    return {"message": posted.message, "mentions": posted.mentions}


# ---------------------------------------------------------------------------
# Mentions
# ---------------------------------------------------------------------------
@router.get("/channels/{cid}/mentions")
async def list_mentions(cid: str) -> list[dict[str, Any]]:
    await _member(cid, store.caller())
    async with SessionLocal() as db:
        return await cq.list_mentions(db, cid)


@router.post("/channels/{cid}/mentions/{mid}/confirm")
async def confirm_mention(cid: str, mid: str, body: ConfirmIn) -> dict[str, Any]:
    """Only the person who asked answers: run the agent as them, or not."""
    principal = store.caller()
    await _member(cid, principal)
    try:
        return await channel_runner.confirm(cid, mid, principal, body.run)
    except cs.ChannelRefused as refused:
        raise _refused(refused) from None


@router.post("/channels/{cid}/mentions/{mid}/cancel")
async def cancel_mention(cid: str, mid: str) -> dict[str, Any]:
    """The person who asked, or the owner, drops an open mention or stops
    its turn; anyone else 404, a mention already final 409."""
    principal = store.caller()
    await _member(cid, principal)
    try:
        return await channel_runner.cancel(cid, mid, principal)
    except cs.ChannelRefused as refused:
        raise _refused(refused) from None


# ---------------------------------------------------------------------------
# Live stream and read marker
# ---------------------------------------------------------------------------
@router.get("/channels/{cid}/stream")
async def channel_stream(cid: str) -> Response:
    principal = store.caller()
    await _member(cid, principal)
    await _refresh_caller(principal)
    return StreamingResponse(live.stream(cid, principal),
                             media_type="text/event-stream", headers=run.SSE_HEADERS)


@router.post("/channels/{cid}/read")
async def mark_read(cid: str, body: ReadIn) -> dict[str, int]:
    principal = store.caller()
    await _member(cid, principal)
    async with SessionLocal() as db:
        return {"position": await cq.mark_read(db, cid, principal, body.position)}


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------
@router.get("/channels/{cid}/files/{fid}")
async def download(cid: str, fid: str,
                   inline: int = Query(default=0, ge=0, le=1)) -> Response:
    """A file of the channel for any member (the chat's own route serves
    only the uploader's files); the chat route's headers."""
    await _member(cid, store.caller())
    async with SessionLocal() as db:
        row = await cq.channel_file(db, cid, fid)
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


@router.get("/channels/{cid}/files/{fid}/preview")
async def file_preview(cid: str, fid: str) -> Response:
    """The viewer's preview of a channel file for any member (the chat
    preview's answer; an ``inline`` one points at the channel download)."""
    await _member(cid, store.caller())
    async with SessionLocal() as db:
        row = await cq.channel_file(db, cid, fid)
    if row is None:
        raise HTTPException(status_code=404, detail=FILE_NOT_FOUND)
    return await preview_response(row, f"{cq.file_url(cid, fid)}?inline=1")
