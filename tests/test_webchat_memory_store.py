"""Storage of agent memory: ``chat_memory_notes`` and ``chat_user_settings``
(``agents/webchat/memory_store.py``, design 2026-12-22).

Owner-scoped notes in a scope (``shared``, ``orchestrator``,
``admin:<name>``, ``mine:<id>``), at most 50 per (principal, scope), the
title one line of 1 to 80 UTF-16 units, the content 1 to 4,000 characters
without control characters other than line feed and tab; and the user's own
memory switch (on when no row was ever written).

Run:  .venv/bin/python -m pytest tests/test_webchat_memory_store.py -q
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import delete, select

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.db import ChatMemoryNote, ChatUserSettings, SessionLocal, init_db  # noqa: E402
from agents.webchat import memory_store as ms  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest.fixture(autouse=True)
async def _clean():
    await init_db()
    async with SessionLocal() as s:
        for model in (ChatMemoryNote, ChatUserSettings):
            await s.execute(delete(model))
        await s.commit()
    yield
    async with SessionLocal() as s:
        for model in (ChatMemoryNote, ChatUserSettings):
            await s.execute(delete(model))
        await s.commit()


async def create(principal: str = ALICE, scope: str = ms.SHARED, title: str = "Language",
                 content: str = "Answer in Dutch.", **kw):
    async with SessionLocal() as s:
        return await ms.create_note(s, principal, scope, title, content,
                                    updated_by=kw.pop("updated_by", ms.BY_USER), **kw)


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------
def test_constants_are_the_contract():
    assert (ms.MAX_NOTES, ms.CONTENT_MAX, ms.TITLE_MAX, ms.SUMMARY_MAX) == (50, 4000, 80, 120)


@pytest.mark.parametrize("value", ["", "   ", "\u200b", "x" * 81, "\U0001F600" * 41, 5, None])
def test_a_title_that_does_not_fit_is_refused(value):
    with pytest.raises(ms.MemoryRefused) as exc:
        ms.clean_title(value)
    assert exc.value.field == "title" and exc.value.detail.startswith("title: ")


def test_a_title_is_made_one_line():
    assert ms.clean_title("  Prefers\nshort\u200b answers \t") == "Prefers short answers"
    assert ms.clean_title("x" * 80) == "x" * 80
    assert ms.clean_title("\U0001F600" * 40) == "\U0001F600" * 40


@pytest.mark.parametrize("value", ["", " \n\t ", "a\x00b", "a\x1bb", "a\ud800b", "x" * 4001, 3])
def test_content_that_does_not_fit_is_refused(value):
    with pytest.raises(ms.MemoryRefused) as exc:
        ms.clean_content(value)
    assert exc.value.field == "content"


def test_content_keeps_line_feeds_and_tabs_and_makes_cr_a_line_feed():
    assert ms.clean_content("a\r\nb\rc\td") == "a\nb\nc\td"
    assert ms.clean_content("x" * 4000) == "x" * 4000


def test_the_summary_is_the_first_non_blank_line_cut_to_120():
    assert ms.summary_of("\n  \nFirst line here\nsecond") == "First line here"
    assert ms.summary_of("y" * 200) == "y" * 120
    assert ms.summary_of("a\u202eb") == "ab"


@pytest.mark.parametrize("scope,kind", [
    ("shared", "shared"), ("orchestrator", "orchestrator"), ("admin:btp-admin", "admin"),
    # The admin agent name rule allows spaces (agents/admin.py; the seed has one).
    ("admin:ABAP Development Agent", "admin"), ("admin:" + "a" * 64, "admin"),
    ("mine:0b5c6c51-8d6b-4f6e-a3f2-2a4b8e0e9f10", "mine"),
])
def test_scope_kinds(scope, kind):
    assert ms.scope_kind(scope) == kind


@pytest.mark.parametrize("scope", ["", "admin:", "mine:", "other", "Shared", "admin:" + "a" * 65,
                                   "admin:a\nb", "admin:   ", "admin:a/b", "admin:a\tb",
                                   "mine:Not-An-Id", "mine:" + "a" * 37, None, 7])
def test_malformed_scopes_have_no_kind(scope):
    assert ms.scope_kind(scope) is None


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------
async def test_create_read_update_delete_owner_scoped():
    row = await create(updated_by=ms.BY_AGENT, conversation_id="conv-1")
    assert (row.principal, row.scope, row.title, row.updated_by) == (
        ALICE, "shared", "Language", "agent")
    assert row.conversation_id == "conv-1"
    async with SessionLocal() as s:
        assert (await ms.get_note(s, ALICE, row.id)).content == "Answer in Dutch."
        assert await ms.get_note(s, BOB, row.id) is None
        assert await ms.get_note(s, ALICE, row.id, scopes=["orchestrator"]) is None
        assert await ms.update_note(s, BOB, row.id, "t", "c", updated_by=ms.BY_USER) is None
    async with SessionLocal() as s:
        updated = await ms.update_note(s, ALICE, row.id, "Language ", "Answer in English.",
                                       updated_by=ms.BY_USER)
        assert (updated.title, updated.content, updated.updated_by) == (
            "Language", "Answer in English.", "user")
    async with SessionLocal() as s:
        assert await ms.delete_note(s, BOB, row.id) is None
        gone = await ms.delete_note(s, ALICE, row.id)
        assert (gone.id, gone.title, gone.scope) == (row.id, "Language", "shared")
        assert await ms.get_note(s, ALICE, row.id) is None


async def test_the_limit_holds_for_saves_at_the_same_moment():
    """Ten saves at once into a scope holding 45 notes: exactly five land."""
    for i in range(ms.MAX_NOTES - 5):
        await create(title=f"note {i}")

    async def one(i: int) -> str:
        try:
            await create(title=f"at once {i}")
        except ms.MemoryRefused as exc:
            return exc.field
        return "saved"

    outcomes = await asyncio.gather(*(one(i) for i in range(10)))
    assert sorted(outcomes) == ["full"] * 5 + ["saved"] * 5
    async with SessionLocal() as s:
        assert len(await ms.list_notes(s, ALICE)) == ms.MAX_NOTES


async def test_at_most_fifty_notes_per_principal_and_scope():
    for i in range(ms.MAX_NOTES):
        await create(title=f"note {i}")
    with pytest.raises(ms.MemoryRefused) as exc:
        await create(title="one too many")
    assert exc.value.field == "full" and exc.value.detail == "This memory is full (50 notes)"
    # Another scope and another user are counted apart.
    await create(scope="orchestrator")
    await create(principal=BOB)
    async with SessionLocal() as s:
        count = len((await s.execute(select(ChatMemoryNote.id).where(
            ChatMemoryNote.principal == ALICE, ChatMemoryNote.scope == "shared"))).all())
    assert count == ms.MAX_NOTES


async def test_list_by_scope_newest_first_and_delete_scope_or_all():
    a = await create(title="a")
    b = await create(title="b")
    c = await create(scope="admin:x", title="c")
    await create(principal=BOB, title="bob's")
    async with SessionLocal() as s:
        listed = await ms.list_notes(s, ALICE)
        assert [n.id for n in listed if n.scope == "shared"] == [b.id, a.id]
        assert [n.id for n in await ms.list_notes(s, ALICE, scopes=["admin:x"])] == [c.id]
        assert await ms.delete_scope(s, ALICE, "admin:x") == 1
        assert [n.id for n in await ms.list_notes(s, ALICE)] == [b.id, a.id]
        assert await ms.delete_scope(s, ALICE, None) == 2
        assert await ms.list_notes(s, ALICE) == []
        assert len(await ms.list_notes(s, BOB)) == 1


async def test_note_answers():
    row = await create(content="\nFirst line\nmore")
    brief = ms.note_brief(row)
    assert set(brief) == {"id", "title", "summary", "updated_at", "updated_by"}
    assert brief["summary"] == "First line" and brief["updated_at"].endswith("+00:00")
    full = ms.note_out(row)
    assert set(full) == {"id", "scope", "title", "content", "updated_at", "updated_by"}


# ---------------------------------------------------------------------------
# The user's switch
# ---------------------------------------------------------------------------
async def test_the_switch_is_on_until_switched_off_and_per_user():
    async with SessionLocal() as s:
        assert await ms.memory_enabled(s, ALICE) is True
        assert await ms.set_memory_enabled(s, ALICE, False) is False
        assert await ms.memory_enabled(s, ALICE) is False
        assert await ms.memory_enabled(s, BOB) is True
        assert await ms.set_memory_enabled(s, ALICE, True) is True
        assert await ms.memory_enabled(s, ALICE) is True
