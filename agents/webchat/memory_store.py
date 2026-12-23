"""Persistence of agent memory: ``chat_memory_notes`` and ``chat_user_settings``
(``agents.db.ChatMemoryNote``, ``ChatUserSettings``; design 2026-12-22).

A note belongs to one principal and one scope: ``shared`` (the "About me"
notes every agent of that user reads), ``orchestrator``, ``admin:<name>`` or
``mine:<id>``. Every read and write takes the principal, and a note of
another principal is simply not found (``None``); the agent's tools narrow
further to the scopes of their turn (``scopes=``). Both writers, the memory
tools (``memory_tools.py``) and the Memory page (``memory_routes.py``), go
through the same rules here: :func:`clean_title`, :func:`clean_content`, the
limit of :data:`MAX_NOTES` per (principal, scope).

No FastAPI here. Statements run on SQLite, Postgres and SAP HANA alike: no
``RETURNING``; ``content`` (``Text``) is never compared, ordered or grouped.
A refusal is :class:`MemoryRefused` with the field it concerns and a fixed
text that never repeats the value.

The limit is checked in the transaction that inserts, as the routines' is:
on SQLite under the write lock taken up front (``begin_exclusive_write``),
on Postgres and HANA after the scope's existing rows are locked ``FOR
UPDATE``. The one gap is theirs too: a scope with no note yet has no row to
lock, so first notes created at the same moment are not serialised.
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agents.db import ChatMemoryNote, ChatUserSettings, begin_exclusive_write, has_row_locks
from agents.ide.models import iso_utc
from agents.text_units import utf16_units
from agents.webchat.store import one_line, utcnow

MAX_NOTES = 50
CONTENT_MAX = 4000
# UTF-16 code units: the column is String(80) and HANA's NVARCHAR counts a
# character outside the BMP as two (agents/text_units.py).
TITLE_MAX = 80
SUMMARY_MAX = 120
SCOPE_MAX = 80
SWITCH_ENV = "CHAT_MEMORY"

SHARED = "shared"
ORCHESTRATOR = "orchestrator"
ADMIN_PREFIX = "admin:"
MINE_PREFIX = "mine:"
BY_AGENT = "agent"
BY_USER = "user"

TITLE_RULE = "title: must be 1 to 80 characters on one line"
CONTENT_EMPTY = "content: must not be empty"
CONTENT_TOO_LONG = "content: must be at most 4,000 characters"
CONTENT_CONTROL = ("content: control characters other than line feed and tab are "
                   "not allowed")
FULL = f"This memory is full ({MAX_NOTES} notes)"

_CONTENT_KEEP = frozenset("\n\t")
# The part after ``admin:``: the admin agent name rule (``AgentPayload.name``
# in agents/admin.py: spaces allowed, the shipped seed has such a name), not
# blank. After ``mine:``: a personal agent's id (``agents.db._chat_uuid``).
_ADMIN_NAME = re.compile(r"[a-zA-Z0-9_\- ]{1,64}")
_MINE_ID = re.compile(r"[0-9a-f-]{1,36}")


def memory_enabled_feature() -> bool:
    """Whether agent memory is on at all: off only for ``CHAT_MEMORY``
    exactly ``0``. Read at every call, like ``CHAT_ROUTINES``."""
    return os.environ.get(SWITCH_ENV) != "0"


class MemoryRefused(ValueError):
    """A write the rules refuse. ``field`` is ``title``, ``content``,
    ``scope`` or ``full``; ``detail`` the fixed text, never the value."""

    def __init__(self, field: str, detail: str) -> None:
        super().__init__(detail)
        self.field = field
        self.detail = detail


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------
def clean_title(value: Any) -> str:
    """The title made one line (control, format and separator characters
    out, whitespace collapsed), refused (never cut) when blank or over
    :data:`TITLE_MAX` UTF-16 units: the channels' name rule."""
    if not isinstance(value, str):
        raise MemoryRefused("title", TITLE_RULE)
    title = one_line(value, len(value))
    if not title or utf16_units(title) > TITLE_MAX:
        raise MemoryRefused("title", TITLE_RULE)
    return title


def clean_content(value: Any) -> str:
    """The content with CR / CRLF made line feeds; refused when blank, over
    :data:`CONTENT_MAX` characters or holding a control character other than
    line feed and tab (a lone surrogate too): the routines' prompt rule."""
    if not isinstance(value, str):
        raise MemoryRefused("content", CONTENT_EMPTY)
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    for ch in text:
        if ch not in _CONTENT_KEEP and unicodedata.category(ch) in ("Cc", "Cs"):
            raise MemoryRefused("content", CONTENT_CONTROL)
    if not text.strip():
        raise MemoryRefused("content", CONTENT_EMPTY)
    if len(text) > CONTENT_MAX:
        raise MemoryRefused("content", CONTENT_TOO_LONG)
    return text


def summary_of(content: str) -> str:
    """The first non-blank line of ``content``, one line, cut to
    :data:`SUMMARY_MAX` characters."""
    for line in content.splitlines():
        summary = one_line(line, SUMMARY_MAX)
        if summary:
            return summary
    return ""


def scope_kind(scope: Any) -> str | None:
    """``shared``, ``orchestrator``, ``admin`` or ``mine`` for a scope of
    the right form, else ``None`` (whether its agent exists is not judged)."""
    if not isinstance(scope, str) or not 0 < len(scope) <= SCOPE_MAX:
        return None
    if scope in (SHARED, ORCHESTRATOR):
        return scope
    if scope.startswith(ADMIN_PREFIX):
        name = scope[len(ADMIN_PREFIX):]
        return "admin" if _ADMIN_NAME.fullmatch(name) and name.strip() else None
    if scope.startswith(MINE_PREFIX) and _MINE_ID.fullmatch(scope[len(MINE_PREFIX):]):
        return "mine"
    return None


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------
def note_brief(row: ChatMemoryNote) -> dict[str, Any]:
    """A note in a listing: no content, its first line as ``summary``."""
    return {"id": row.id, "title": row.title, "summary": summary_of(row.content),
            "updated_at": iso_utc(row.updated_at), "updated_by": row.updated_by}


def note_out(row: ChatMemoryNote) -> dict[str, Any]:
    return {"id": row.id, "scope": row.scope, "title": row.title, "content": row.content,
            "updated_at": iso_utc(row.updated_at), "updated_by": row.updated_by}


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------
def _owned(principal: str, scopes: list[str] | None) -> list[Any]:
    terms = [ChatMemoryNote.principal == principal]
    if scopes is not None:
        terms.append(ChatMemoryNote.scope.in_(scopes))
    return terms


async def list_notes(db: AsyncSession, principal: str,
                     scopes: list[str] | None = None) -> list[ChatMemoryNote]:
    """The principal's notes (of ``scopes`` when given), newest first."""
    return list((await db.execute(
        select(ChatMemoryNote).where(*_owned(principal, scopes))
        .order_by(ChatMemoryNote.updated_at.desc(), ChatMemoryNote.id)
    )).scalars().all())


async def get_note(db: AsyncSession, principal: str, note_id: Any,
                   scopes: list[str] | None = None) -> ChatMemoryNote | None:
    if not isinstance(note_id, str) or not note_id or len(note_id) > 36:
        return None
    return (await db.execute(
        select(ChatMemoryNote).where(ChatMemoryNote.id == note_id,
                                     *_owned(principal, scopes))
    )).scalar_one_or_none()


async def create_note(db: AsyncSession, principal: str, scope: str, title: Any,
                      content: Any, *, updated_by: str,
                      conversation_id: str | None = None) -> ChatMemoryNote:
    """Insert a note; :class:`MemoryRefused` for a title, content or scope
    the rules refuse, and (``full``) at :data:`MAX_NOTES` in the scope."""
    title, content = clean_title(title), clean_content(content)
    if scope_kind(scope) is None:
        raise MemoryRefused("scope", "scope: not a memory scope")
    now = utcnow()
    await begin_exclusive_write(db)
    try:
        if has_row_locks(db):
            await db.execute(select(ChatMemoryNote.id)
                             .where(*_owned(principal, [scope])).with_for_update())
        count = (await db.execute(
            select(func.count()).select_from(ChatMemoryNote)
            .where(*_owned(principal, [scope]))
        )).scalar_one()
        if count >= MAX_NOTES:
            raise MemoryRefused("full", FULL)
        row = ChatMemoryNote(principal=principal, scope=scope, title=title, content=content,
                             updated_by=updated_by, conversation_id=conversation_id,
                             created_at=now, updated_at=now)
        db.add(row)
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    await db.refresh(row)
    return row


async def update_note(db: AsyncSession, principal: str, note_id: Any, title: Any,
                      content: Any, *, updated_by: str, conversation_id: str | None = None,
                      scopes: list[str] | None = None) -> ChatMemoryNote | None:
    """Replace a note's title and content; ``None`` when it is not the
    principal's (or not in ``scopes``). The note keeps its scope."""
    title, content = clean_title(title), clean_content(content)
    row = await get_note(db, principal, note_id, scopes)
    if row is None:
        return None
    row.title, row.content, row.updated_by = title, content, updated_by
    if conversation_id is not None:
        row.conversation_id = conversation_id
    row.updated_at = utcnow()
    await db.commit()
    await db.refresh(row)
    return row


async def delete_note(db: AsyncSession, principal: str, note_id: Any,
                      scopes: list[str] | None = None) -> ChatMemoryNote | None:
    """Delete one note; answers the row as it was (its title and scope tell
    the turn what went), ``None`` when it is not the principal's."""
    row = await get_note(db, principal, note_id, scopes)
    if row is None:
        return None
    result = await db.execute(
        delete(ChatMemoryNote).where(ChatMemoryNote.id == row.id, *_owned(principal, scopes))
        .execution_options(synchronize_session=False))
    await db.commit()
    return row if (result.rowcount or 0) == 1 else None


async def delete_scope(db: AsyncSession, principal: str, scope: str | None, *,
                       commit: bool = True) -> int:
    """Delete the principal's notes of ``scope``, or all of them for
    ``None``; answers how many went. ``commit=False`` leaves the write in the
    caller's transaction (a personal agent's delete)."""
    result = await db.execute(
        delete(ChatMemoryNote)
        .where(*_owned(principal, None if scope is None else [scope]))
        .execution_options(synchronize_session=False))
    if commit:
        await db.commit()
    return result.rowcount or 0


# ---------------------------------------------------------------------------
# The user's switch
# ---------------------------------------------------------------------------
async def memory_enabled(db: AsyncSession, principal: str) -> bool:
    """The user's memory switch: on unless they switched it off."""
    stored = (await db.execute(
        select(ChatUserSettings.memory_enabled).where(ChatUserSettings.principal == principal)
    )).scalar_one_or_none()
    return stored is None or bool(stored)


async def set_memory_enabled(db: AsyncSession, principal: str, enabled: bool) -> bool:
    """Write the switch (the row is made the first time); answers it."""
    row = await db.get(ChatUserSettings, principal)
    if row is None:
        db.add(ChatUserSettings(principal=principal, memory_enabled=1 if enabled else 0,
                                updated_at=utcnow()))
    else:
        row.memory_enabled = 1 if enabled else 0
        row.updated_at = utcnow()
    try:
        await db.commit()
    except Exception:
        # A first write of the same user at the same moment: theirs is
        # there now, so this one updates it.
        await db.rollback()
        row = await db.get(ChatUserSettings, principal)
        if row is None:
            raise
        row.memory_enabled = 1 if enabled else 0
        row.updated_at = utcnow()
        await db.commit()
    return enabled
