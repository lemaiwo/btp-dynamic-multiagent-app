"""HTTP routes of agent memory: ``/chat/api/my/memory`` (design 2026-12-22).

The router's own prefix is ``/my/memory``: it is included by
``my_routes.router`` (prefix ``/chat/api``, behind ``require_user``), like
the routines'. Every route is owner-scoped by the caller's principal
(``store.caller``): another user's note is a 404 ``No such note``. With
``CHAT_MEMORY=0`` every route is a 404 before the body is read.

A body that does not have the declared shape is the app's 422 without the
input (``agents/validation_errors.py``); a title, content or scope the rules
refuse is a 422 whose ``detail`` names the field (``title: ...``); a full
scope is 409. No refusal repeats a value. No admin route reads memory, and
memory is in no export.

``scopes`` of the listing always starts with ``shared`` ("About me"), then
the scopes that hold notes: ``orchestrator``, the admin agents by name, the
caller's personal agents by name. ``exists`` says whether the scope's agent
is usable now (an admin agent that is gone, renamed or no longer
chat-usable, a personal agent that was deleted: ``false``); its notes stay
listed until the user deletes them.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from agents.db import ChatUserAgent, SessionLocal
from agents.webchat import memory_store as ms
from agents.webchat import store
from agents.webchat import user_agents as ua

NOT_FOUND = "No such note"
NO_SCOPE = "scope: not a memory scope"
NOT_WRITABLE = "scope: not a memory you can write to"
SHARED_NAME = "About me"
_KIND_ORDER = {"shared": 0, "orchestrator": 1, "admin": 2, "mine": 3}


async def _switched_on() -> None:
    if not ms.memory_enabled_feature():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/my/memory", tags=["webchat"], dependencies=[Depends(_switched_on)])

# Bounds of the body; the rules themselves are memory_store's (and answer
# with a fixed text): the bound only keeps an oversized body out.
_Text = Annotated[str, Field(max_length=ms.CONTENT_MAX * 2)]


class NoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope: Annotated[str, Field(max_length=ms.SCOPE_MAX * 2)]
    title: _Text
    content: _Text


class NoteChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: _Text
    content: _Text


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool


def _refused(exc: ms.MemoryRefused) -> HTTPException:
    if exc.field == "full":
        return HTTPException(status_code=409, detail=exc.detail)
    return HTTPException(status_code=422, detail=exc.detail)


async def _scope_names(db: Any, principal: str,
                       scopes: list[str]) -> dict[str, tuple[str | None, bool]]:
    """``(name, exists)`` of every scope, from the current agents."""
    out: dict[str, tuple[str | None, bool]] = {
        ms.SHARED: (SHARED_NAME, True), ms.ORCHESTRATOR: (store.ORCHESTRATOR_NAME, True)}
    admin = [s for s in scopes if ms.scope_kind(s) == "admin"]
    mine = [s for s in scopes if ms.scope_kind(s) == "mine"]
    if admin:
        usable = await ua.chat_agents(db)
        for scope in admin:
            name = scope[len(ms.ADMIN_PREFIX):]
            out[scope] = (name, name in usable)
    if mine:
        ids = [s[len(ms.MINE_PREFIX):] for s in mine]
        rows = dict((await db.execute(
            select(ChatUserAgent.id, ChatUserAgent.name).where(
                ChatUserAgent.principal == principal, ChatUserAgent.id.in_(ids))
        )).all())
        for scope, rid in zip(mine, ids):
            out[scope] = (rows.get(rid), rid in rows)
    return out


async def _writable(db: Any, principal: str, scope: str) -> bool:
    """A scope the caller may add a note to from the page: shared, the
    orchestrator, a chat-usable admin agent, one of their own agents."""
    kind = ms.scope_kind(scope)
    if kind in ("shared", "orchestrator"):
        return True
    if kind is None:
        return False
    names = await _scope_names(db, principal, [scope])
    return names[scope][1]


@router.get("")
async def get_memory() -> dict[str, Any]:
    principal = store.caller()
    async with SessionLocal() as db:
        enabled = await ms.memory_enabled(db, principal)
        rows = await ms.list_notes(db, principal)
        by_scope: dict[str, list[Any]] = {ms.SHARED: []}
        for row in rows:
            by_scope.setdefault(row.scope, []).append(row)
        names = await _scope_names(db, principal, list(by_scope))
    scopes = []
    for scope, notes in by_scope.items():
        kind = ms.scope_kind(scope) or "admin"
        name, exists = names.get(scope, (None, False))
        scopes.append({"scope": scope, "kind": kind, "name": name, "exists": exists,
                       "notes": [ms.note_brief(r) for r in notes]})
    scopes.sort(key=lambda x: (_KIND_ORDER.get(x["kind"], 9), (x["name"] or "").casefold(),
                               x["scope"]))
    return {"enabled": enabled,
            "limits": {"notes": ms.MAX_NOTES, "content": ms.CONTENT_MAX,
                       "title": ms.TITLE_MAX},
            "scopes": scopes}


@router.delete("", status_code=204)
async def forget(scope: str | None = None) -> Response:
    """Delete every note of the caller, or those of one ``scope``."""
    if scope is not None and ms.scope_kind(scope) is None:
        raise HTTPException(status_code=422, detail=NO_SCOPE)
    async with SessionLocal() as db:
        await ms.delete_scope(db, store.caller(), scope)
    return Response(status_code=204)


@router.put("/settings")
async def put_settings(body: SettingsIn) -> dict[str, bool]:
    async with SessionLocal() as db:
        return {"enabled": await ms.set_memory_enabled(db, store.caller(), body.enabled)}


@router.get("/notes/{nid}")
async def get_note(nid: str) -> dict[str, Any]:
    async with SessionLocal() as db:
        row = await ms.get_note(db, store.caller(), nid)
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return ms.note_out(row)


@router.post("/notes", status_code=201)
async def create_note(body: NoteIn) -> dict[str, Any]:
    principal = store.caller()
    async with SessionLocal() as db:
        if not await _writable(db, principal, body.scope):
            raise HTTPException(status_code=422, detail=NOT_WRITABLE)
        try:
            row = await ms.create_note(db, principal, body.scope, body.title, body.content,
                                       updated_by=ms.BY_USER)
        except ms.MemoryRefused as exc:
            raise _refused(exc) from None
    return ms.note_out(row)


@router.put("/notes/{nid}")
async def replace_note(nid: str, body: NoteChange) -> dict[str, Any]:
    async with SessionLocal() as db:
        try:
            row = await ms.update_note(db, store.caller(), nid, body.title, body.content,
                                       updated_by=ms.BY_USER)
        except ms.MemoryRefused as exc:
            raise _refused(exc) from None
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return ms.note_out(row)


@router.delete("/notes/{nid}", status_code=204)
async def delete_note(nid: str) -> Response:
    async with SessionLocal() as db:
        if await ms.delete_note(db, store.caller(), nid) is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
    return Response(status_code=204)
