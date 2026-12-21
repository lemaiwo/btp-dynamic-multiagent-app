"""Storage of team channels (``agents/webchat/channels_store.py``) and the
columns and tables they add to the database (HANA schema generation 20).

A channel is a ``chat_conversations`` row of kind ``channel``; the regular
chat's reads never see one and the channel reads never see a chat. Members,
agents, the invite (its SHA-256 only), the known users and the mention queue
are tables of their own. ``agent_configs.channel_safe`` is stored 1 only for
the boolean ``True`` and kept when a writer does not carry it.

Run:  .venv/bin/python -m pytest tests/test_webchat_channels_storage.py -q
"""

from __future__ import annotations

import hashlib
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.db import (  # noqa: E402
    AgentConfig,
    ChatChannelAgent,
    ChatChannelInvite,
    ChatChannelMember,
    ChatChannelMention,
    ChatConversation,
    ChatKnownUser,
    ChatMessage,
    SessionLocal,
    init_db,
    upsert_agent,
)
from agents.text_units import utf16_units  # noqa: E402
from agents.webchat import channels_store as cs  # noqa: E402
from agents.webchat import store  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
SERVERS = [{"url": "https://mcp.example.com/mcp", "auth_mode": "none"}]


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatChannelMention, ChatChannelInvite, ChatChannelAgent,
                      ChatChannelMember, ChatKnownUser, ChatMessage, ChatConversation,
                      AgentConfig):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean():
    await init_db()
    await wipe()
    yield
    await wipe()


async def new_channel(owner: str = ALICE, name: str = "Team") -> ChatConversation:
    async with SessionLocal() as db:
        return await cs.create_channel(db, owner, name)


# --- the model ---------------------------------------------------------------

async def test_a_channel_is_a_conversation_of_kind_channel_owned_by_its_creator() -> None:
    conv = await new_channel()
    assert conv.kind == "channel" and conv.principal == ALICE and conv.title == "Team"
    assert conv.status == "idle"
    async with SessionLocal() as db:
        members = (await db.execute(select(ChatChannelMember))).scalars().all()
        chat = await store.create_conversation(db, ALICE, title="x", model=None)
    assert [(m.conversation_id, m.principal, m.role) for m in members] == [
        (conv.id, ALICE, "owner")]
    assert members[0].last_read_position == 0 and members[0].joined_at is not None
    assert chat.kind == "chat"


async def test_the_chat_reads_never_see_a_channel_and_the_other_way_round() -> None:
    conv = await new_channel()
    async with SessionLocal() as db:
        chat_id = (await store.create_conversation(db, ALICE, title="x", model=None)).id
        assert await store.get_conversation(db, conv.id, ALICE) is None
        assert [c.id for c in await store.list_conversations(db, ALICE)] == [chat_id]
        assert await store.delete_conversation(db, conv.id, ALICE) is False
        assert await cs.get_channel(db, chat_id) is None
        assert (await cs.get_channel(db, conv.id)).id == conv.id
        assert await cs.membership(db, chat_id, ALICE) is None


async def test_a_channel_name_is_one_line_and_cut() -> None:
    conv = await new_channel(name="  Ops\nteam\u202e " + "x" * 200)
    assert conv.title.startswith("Ops team") and len(conv.title) <= 120
    assert "\u202e" not in conv.title and "\n" not in conv.title


# --- known users --------------------------------------------------------------

async def test_a_known_user_is_inserted_then_updated_and_cut_to_255_utf16_units() -> None:
    long_name = "\U0001F600" * 200  # 400 UTF-16 units
    async with SessionLocal() as db:
        await cs.upsert_known_user(db, ALICE, name=long_name, email="a\u0000lice@x.example",
                                   advanced=True)
        row = await db.get(ChatKnownUser, ALICE)
        assert utf16_units(row.name) <= 255 and row.name == "\U0001F600" * 127
        assert row.email == "alice@x.example" and row.advanced == 1
        first_seen = row.last_seen_at
        await cs.upsert_known_user(db, ALICE, name="Alice A", email=None, advanced=False)
        db.expire_all()
        row = await db.get(ChatKnownUser, ALICE)
    assert (row.name, row.email, row.advanced) == ("Alice A", None, 0)
    assert row.last_seen_at >= first_seen


async def test_the_search_is_case_insensitive_on_name_email_and_id_and_capped() -> None:
    async with SessionLocal() as db:
        for n in range(12):
            await cs.upsert_known_user(db, f"user{n:02}@corp.example", name=f"Person {n:02}",
                                       email=f"P{n:02}@Mail.example", advanced=False)
        await cs.upsert_known_user(db, ALICE, name="Alice Person", email=ALICE, advanced=True)
        found = await cs.search_known_users(db, "PERSON", exclude=ALICE)
        assert len(found) == cs.MAX_SEARCH == 10
        assert all(set(u) == {"principal", "name", "email"} for u in found)
        assert ALICE not in [u["principal"] for u in found]
        assert [u["principal"] for u in await cs.search_known_users(
            db, "person 03", exclude=ALICE)] == ["user03@corp.example"]
        assert [u["principal"] for u in await cs.search_known_users(
            db, "p05@mail", exclude=ALICE)] == ["user05@corp.example"]
        assert [u["principal"] for u in await cs.search_known_users(
            db, "USER07@CORP", exclude=ALICE)] == ["user07@corp.example"]
        # LIKE wildcards are plain characters.
        assert await cs.search_known_users(db, "%%%", exclude=ALICE) == []
        assert await cs.search_known_users(db, "___", exclude=ALICE) == []


# --- members, agents, invites ---------------------------------------------------

async def test_the_invite_is_stored_as_its_sha256_only_and_a_reset_replaces_it() -> None:
    conv = await new_channel()
    async with SessionLocal() as db:
        token = await cs.reset_invite(db, conv.id, ALICE)
        assert len(token) >= 43 and set(token) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
        rows = (await db.execute(select(ChatChannelInvite))).scalars().all()
        assert len(rows) == 1
        assert rows[0].token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert token not in (rows[0].token_hash, rows[0].created_by)
        assert (await cs.channel_for_token(db, token)).id == conv.id
        newer = await cs.reset_invite(db, conv.id, ALICE)
        assert newer != token
        assert await cs.channel_for_token(db, token) is None
        assert (await cs.channel_for_token(db, newer)).id == conv.id
        assert len((await db.execute(select(ChatChannelInvite))).scalars().all()) == 1
        await cs.revoke_invite(db, conv.id)
        assert await cs.channel_for_token(db, newer) is None
        assert await cs.channel_for_token(db, "") is None


async def test_delete_removes_the_children_and_waits_for_a_running_agent() -> None:
    conv = await new_channel()
    async with SessionLocal() as db:
        db.add_all([
            ChatChannelMember(conversation_id=conv.id, principal=BOB, role="member"),
            ChatChannelAgent(conversation_id=conv.id, agent_name="helper", added_by=ALICE),
            ChatMessage(conversation_id=conv.id, position=1, role="user", content="hi",
                        author_kind="person", author=ALICE, author_name="Alice"),
            ChatChannelMention(conversation_id=conv.id, message_id="m", agent_name="helper",
                               requested_by=ALICE, chain_id="c"),
        ])
        await db.commit()
        await cs.reset_invite(db, conv.id, ALICE)
        await db.execute(update(ChatConversation).where(ChatConversation.id == conv.id)
                         .values(status="running"))
        await db.commit()
        assert await cs.delete_channel(db, conv.id) is False
        await db.execute(update(ChatConversation).where(ChatConversation.id == conv.id)
                         .values(status="idle"))
        await db.commit()
        assert await cs.delete_channel(db, conv.id) is True
        for model in (ChatConversation, ChatChannelMember, ChatChannelAgent,
                      ChatChannelInvite, ChatChannelMention, ChatMessage):
            assert (await db.execute(select(model))).scalars().all() == [], model


async def test_retention_purge_removes_a_channel_with_its_children() -> None:
    conv = await new_channel()
    async with SessionLocal() as db:
        db.add(ChatChannelAgent(conversation_id=conv.id, agent_name="helper", added_by=ALICE))
        await db.execute(update(ChatConversation).where(ChatConversation.id == conv.id)
                         .values(updated_at=store.utcnow() - timedelta(days=400)))
        await db.commit()
        await cs.reset_invite(db, conv.id, ALICE)
        assert await store.purge_older_than(db, 180) == 1
        for model in (ChatChannelMember, ChatChannelAgent, ChatChannelInvite):
            assert (await db.execute(select(model))).scalars().all() == [], model


async def test_unread_counts_the_messages_after_the_members_read_position() -> None:
    conv = await new_channel()
    async with SessionLocal() as db:
        db.add(ChatChannelMember(conversation_id=conv.id, principal=BOB, role="member",
                                 last_read_position=1))
        db.add_all([ChatMessage(conversation_id=conv.id, position=p, role="user",
                                content=f"m{p}", author_kind="person", author=ALICE)
                    for p in (1, 2, 3)])
        await db.commit()
        listed_bob = await cs.list_channels(db, BOB)
        listed_alice = await cs.list_channels(db, ALICE)
        assert await cs.list_channels(db, CAROL) == []
    assert [(c["id"], c["unread"], c["role"], c["members"], c["agents"])
            for c in listed_bob] == [(conv.id, 2, "member", 2, 0)]
    assert listed_alice[0]["unread"] == 3 and listed_alice[0]["role"] == "owner"
    assert set(listed_alice[0]) == {"id", "name", "owner", "role", "unread", "updated_at",
                                    "members", "agents", "status"}


async def test_messages_after_a_position_carry_their_author() -> None:
    conv = await new_channel()
    async with SessionLocal() as db:
        db.add_all([ChatMessage(conversation_id=conv.id, position=p, role="user",
                                content=f"m{p}", author_kind="person", author=ALICE,
                                author_name="Alice")
                    for p in (1, 2)])
        # An agent's answer carries the mention it answered (Task 2 writes it).
        db.add(ChatMessage(conversation_id=conv.id, position=3, role="assistant",
                           content="m3", author_kind="agent", author="helper",
                           author_name="helper", mention_id="mention-1"))
        await db.commit()
        out = await cs.list_messages(db, conv.id, after=1)
    assert [m["position"] for m in out] == [2, 3]
    assert set(out[0]) == {"id", "position", "role", "author_kind", "author", "author_name",
                           "content", "parts", "status", "created_at", "mention_id",
                           "files"}
    assert out[0]["files"] == []
    assert out[0]["mention_id"] is None and out[1]["mention_id"] == "mention-1"
    assert (out[0]["author_kind"], out[0]["author"], out[0]["author_name"]) == (
        "person", ALICE, "Alice")


# --- the admin switch ---------------------------------------------------------

async def test_channel_safe_is_stored_only_for_true_and_kept_when_not_sent() -> None:
    async def write(**kw) -> AgentConfig:
        async with SessionLocal() as db:
            return await upsert_agent(db, name="safe", description="d", instructions="i",
                                      mcp_servers=SERVERS, skills=[], **kw)

    assert (await write()).channel_safe == 0
    assert (await write(channel_safe=True)).channel_safe == 1
    kept = await write()
    assert kept.channel_safe == 1
    assert kept.to_dict()["channel_safe"] is True and kept.to_export()["channel_safe"] is True
    assert (await write(channel_safe="true")).channel_safe == 0
    assert (await write(channel_safe=True)).channel_safe == 1
    assert (await write(channel_safe=False)).channel_safe == 0


# --- review fixes (round 1) ----------------------------------------------------

async def test_a_join_rechecks_the_token_under_the_lock() -> None:
    """A reset (or a revoke) between the token lookup and the join: the join
    is refused like an unknown token and nobody is admitted."""
    conv = await new_channel()
    async with SessionLocal() as db:
        token = await cs.reset_invite(db, conv.id, ALICE)
        found = await cs.channel_for_token(db, token)
    async with SessionLocal() as db:
        await cs.reset_invite(db, conv.id, ALICE)
    async with SessionLocal() as db:
        with pytest.raises(cs.ChannelRefused) as refused:
            await cs.join(db, found.id, BOB, token=token, advanced=True)
    assert (refused.value.status, refused.value.detail) == (404, "No such channel")
    async with SessionLocal() as db:
        token = await cs.reset_invite(db, conv.id, ALICE)
        await cs.revoke_invite(db, conv.id)
    async with SessionLocal() as db:
        with pytest.raises(cs.ChannelRefused):
            await cs.join(db, conv.id, BOB, token=token, advanced=True)
        assert await cs.membership(db, conv.id, BOB) is None
        token = await cs.reset_invite(db, conv.id, ALICE)
    async with SessionLocal() as db:
        await cs.join(db, conv.id, BOB, token=token, advanced=True)
        assert (await cs.membership(db, conv.id, BOB)).role == "member"


async def test_an_add_after_the_channel_was_deleted_is_a_404_and_leaves_no_row() -> None:
    conv = await new_channel()
    async with SessionLocal() as db:
        await cs.upsert_known_user(db, BOB, name="Bob", email=BOB, advanced=False)
        assert await cs.delete_channel(db, conv.id) is True
    async with SessionLocal() as db:
        with pytest.raises(cs.ChannelRefused) as refused:
            await cs.add_member(db, conv.id, BOB)
        assert refused.value.status == 404
        with pytest.raises(cs.ChannelRefused):
            await cs.add_agent(db, conv.id, "helper", added_by=ALICE)
        with pytest.raises(cs.ChannelRefused):
            await cs.reset_invite(db, conv.id, ALICE)
        with pytest.raises(cs.ChannelRefused):
            await cs.revoke_invite(db, conv.id)
        for model in (ChatChannelMember, ChatChannelAgent, ChatChannelInvite):
            assert (await db.execute(select(model))).scalars().all() == [], model
