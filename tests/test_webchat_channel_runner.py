"""Team channel posting, the mention queue and its runner
(``agents/webchat/channel_runner.py``, ``channel_queue.py``), and the routes
that reach them (``channel_routes.py``: messages, mentions, confirm, stream,
read, files).

The agents are real pydantic-ai agents on a ``FunctionModel`` set as the
registry's specialists (``run.registry``), run straight as the web chat runs
``admin:<name>``; each records who it ran as and what it was sent. The
routes run on a bare app behind the harness of
``tests/test_webchat_channel_routes.py``.

Run:  .venv/bin/python -m pytest tests/test_webchat_channel_runner.py -q
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai import Agent
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agents import auth  # noqa: E402
from agents.access import effective_tier  # noqa: E402
from agents.auth import current_claims, current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatChannelAgent,
    ChatChannelMember,
    ChatChannelMention,
    ChatConversation,
    ChatMessage,
    SessionLocal,
    init_db,
)
from agents.progress import is_interactive  # noqa: E402
from agents.webchat import channel_live as live  # noqa: E402
from agents.webchat import channel_queue as cq  # noqa: E402
from agents.webchat import channel_runner as cr  # noqa: E402
from agents.webchat import run, store  # noqa: E402
from tests.test_webchat_channel_routes import (  # noqa: E402
    ALICE,
    BOB,
    CAROL,
    CH,
    admin_agent,
    as_,
    bound_app,
    known,
    make,
    wipe,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class Agents:
    """The registry's specialists: one FunctionModel per agent name."""

    def __init__(self) -> None:
        self.answers: dict[str, list[str]] = {}
        self.calls: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()

    def agent(self, name: str) -> Agent:
        async def stream(messages, info):
            content = messages[-1].parts[-1].content
            texts = [c for c in content if isinstance(c, str)] if not isinstance(
                content, str) else [content]
            self.calls.append({
                "agent": name, "prompt": "\n".join(texts),
                "binary": [c for c in content if not isinstance(c, str)]
                if not isinstance(content, str) else [],
                "principal": current_principal.get(), "jwt": current_jwt.get(),
                "claims": current_claims.get(), "tier": effective_tier(),
                "interactive": is_interactive(),
            })
            self.started.set()
            if self.gate is not None:
                await self.gate.wait()
            queue = self.answers.get(name) or [f"{name} answers."]
            yield queue.pop(0) if len(queue) > 1 else queue[0]

        return Agent(FunctionModel(stream_function=stream, model_name=f"{name}-model"))


@pytest.fixture
async def agents(monkeypatch, real_agents_and_mcp):
    fake = Agents()
    specialists = {n: fake.agent(n) for n in ("helper", "analyst", "sap-reader", "expert")}
    monkeypatch.setattr(run, "registry", SimpleNamespace(
        orchestrator=None, loaded=True,
        build=SimpleNamespace(specialists=specialists, in_flight=None)))
    monkeypatch.setattr(run, "HEARTBEAT_QUIET_SECONDS", 3600.0)
    yield fake
    await cr.stop()
    await run.cancel_all_chat_runs()
    run._turns.clear()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run.catalog, "default_name", lambda: "default-model")
    await init_db()
    await wipe()
    yield
    await cr.stop()
    await wipe()
    auth._validator, auth._validator_checked = saved


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=bound_app()),
                           base_url="http://test") as c:
        yield c


async def channel(client, *, members=(BOB,), agents=("helper",)) -> str:
    await known(ALICE, BOB, CAROL)
    cid = (await make(client))["id"]
    for m in members:
        assert (await client.post(f"{CH}/{cid}/members", json={"principal": m})).status_code == 200
    for a in agents:
        assert (await client.post(f"{CH}/{cid}/agents", json={"name": a})).status_code == 200
    return cid


async def plain_agent(name: str, **kw) -> None:
    """An agent that acts as nobody: no confirmation needed."""
    await admin_agent(name, **kw)
    async with SessionLocal() as s:
        await s.execute(update(AgentConfig).where(AgentConfig.name == name)
                        .values(auth_mode="none"))
        await s.commit()


async def say(client, cid: str, text: str, user: str = ALICE, files=None) -> Any:
    parts = [("text", (None, text))] + list((files or {}).items())
    return await client.post(f"{CH}/{cid}/messages", files=parts, headers=as_(user))


async def settle(cid: str) -> None:
    for _ in range(200):
        task = cr._workers.get(cid)
        if task is None:
            return
        await asyncio.wait_for(asyncio.shield(task), 10)
    raise AssertionError("the worker did not settle")


async def mentions(cid: str) -> list[ChatChannelMention]:
    async with SessionLocal() as s:
        return list((await s.execute(
            select(ChatChannelMention).where(ChatChannelMention.conversation_id == cid)
            .order_by(ChatChannelMention.created_at))).scalars().all())


async def messages(cid: str) -> list[ChatMessage]:
    async with SessionLocal() as s:
        return list((await s.execute(
            select(ChatMessage).where(ChatMessage.conversation_id == cid)
            .order_by(ChatMessage.position))).scalars().all())


def collect(cid: str):
    """A subscriber of the channel and a function answering what it got."""
    queue = live.subscribe(cid, ALICE).queue
    got: list[tuple[str, dict[str, Any]]] = []

    def drain() -> list[tuple[str, dict[str, Any]]]:
        while not queue.empty():
            got.append(queue.get_nowait())
        return got

    return drain, queue


MENTION_KEYS = {"id", "message_id", "agent", "requested_by", "requested_by_name", "depth",
                "status", "error", "parent_mention_id", "handed_off_by", "origin_message_id"}


# --- posting and one turn ------------------------------------------------------------

async def test_a_mention_is_answered_as_the_person_who_asked(client, agents,
                                                            monkeypatch) -> None:
    ledger: list[dict[str, Any]] = []

    async def record(db, **kw):
        ledger.append(kw)

    monkeypatch.setattr(store, "write_model_usage_separately", record)
    await plain_agent("helper")
    cid = await channel(client)
    async with SessionLocal() as s:
        before = (await s.get(ChatConversation, cid)).updated_at
    await say(client, cid, "Morning all.", user=BOB)
    drain, _q = collect(cid)
    r = await say(client, cid, "@helper what is the quota?", user=BOB)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["message"]["author_kind"] == "person" and body["message"]["author"] == BOB
    # A post refreshes the poster's known-user row from their claims.
    assert body["message"]["author_name"] == "Bob Basic" and body["message"]["files"] == []
    [m] = body["mentions"]
    assert set(m) == MENTION_KEYS
    assert (m["agent"], m["requested_by"], m["requested_by_name"], m["depth"], m["status"]) == (
        "helper", BOB, "Bob Basic", 0, "queued")
    assert m["message_id"] == body["message"]["id"]
    await settle(cid)
    [call] = agents.calls
    assert (call["principal"], call["jwt"], call["claims"]["user_name"]) == (
        BOB, f"jwt-of-{BOB}", BOB)
    assert call["interactive"] is False
    assert '<channel-message author="Bob Basic" kind="person">\nMorning all.' in call["prompt"]
    assert call["prompt"].rstrip().endswith("@helper what is the quota?\n</channel-message>")
    rows = await messages(cid)
    answer = rows[-1]
    assert (answer.author_kind, answer.author, answer.author_name, answer.status,
            answer.content, answer.mention_id) == (
        "agent", "helper", "helper", "done", "helper answers.", m["id"])
    [row] = await mentions(cid)
    assert row.status == "done" and row.finished_at is not None
    # The turn's cost goes to the ledger as a chat turn under the channel.
    assert [(e["source"], e["ref_id"], e["parent_id"]) for e in ledger] == [
        ("chat", answer.id, cid)]
    async with SessionLocal() as s:
        conv = await s.get(ChatConversation, cid)
        assert conv.status == "idle" and conv.updated_at > before
    events = drain()
    kinds = [e for e, _ in events]
    assert kinds[0] == "message" and kinds[1] == "mention"
    for event, data in events:
        if event in {"text", "tool", "agent", "file", "note", "usage", "done", "error"}:
            assert data["mention_id"] == m["id"], event
    done = next(d for e, d in events if e == "done")
    assert done["message_id"] == answer.id and done["status"] == "done"
    stored = [d for e, d in events if e == "message" and d["author_kind"] == "agent"]
    assert stored and stored[0]["mention_id"] == m["id"]
    assert kinds.index("message", 2) < kinds.index("done")
    statuses = [d["status"] for e, d in events if e == "mention"]
    assert statuses == ["queued", "running", "done"]


async def test_no_mention_no_turn_and_unknown_names_are_text(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    r = await say(client, cid, "hello @nobody and mail@helper")
    assert r.status_code == 201 and r.json()["mentions"] == []
    await settle(cid)
    assert agents.calls == [] and await mentions(cid) == []


async def test_posting_needs_membership_and_text(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    assert (await say(client, cid, "@helper hi", user=CAROL)).status_code == 404
    assert (await say(client, cid, "   ")).status_code == 422
    assert (await say(client, "no-such", "hi")).status_code == 404


async def test_two_mentions_run_one_at_a_time_in_order(client, agents) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    agents.gate = asyncio.Event()
    r = await say(client, cid, "@analyst and @helper and @ANALYST again")
    assert [m["agent"] for m in r.json()["mentions"]] == ["analyst", "helper"]
    await asyncio.wait_for(agents.started.wait(), 5)
    states = [m.status for m in await mentions(cid)]
    assert states == ["running", "queued"]
    # People post while a turn runs.
    assert (await say(client, cid, "still here", user=BOB)).status_code == 201
    agents.gate.set()
    await settle(cid)
    assert [c["agent"] for c in agents.calls] == ["analyst", "helper"]
    positions = [(m.author, m.position) for m in await messages(cid)]
    assert len({p for _, p in positions}) == len(positions)


# --- confirmation ------------------------------------------------------------------

async def test_an_agent_acting_as_the_user_waits_for_the_person_who_asked(
        client, agents) -> None:
    await admin_agent("sap-reader")  # its MCP server is on jwt: acts as the user
    cid = await channel(client, agents=("sap-reader",))
    r = await say(client, cid, "@sap-reader read the order", user=BOB)
    mid = r.json()["mentions"][0]["id"]
    await settle(cid)
    assert agents.calls == [] and (await mentions(cid))[0].status == "awaiting_confirm"
    url = f"{CH}/{cid}/mentions/{mid}/confirm"
    assert (await client.post(url, json={"run": True}, headers=as_(ALICE))).status_code == 404
    assert (await client.post(url, json={"run": "yes"}, headers=as_(BOB))).status_code == 422
    listed = (await client.get(f"{CH}/{cid}/mentions", headers=as_(ALICE))).json()
    assert [m["status"] for m in listed] == ["awaiting_confirm"]
    ok = await client.post(url, json={"run": True}, headers=as_(BOB))
    assert ok.status_code == 200, ok.text
    assert set(ok.json()) == MENTION_KEYS and ok.json()["status"] in {"queued", "running"}
    await settle(cid)
    assert [c["principal"] for c in agents.calls] == [BOB]
    assert (await mentions(cid))[0].status == "done"
    again = await client.post(url, json={"run": True}, headers=as_(BOB))
    assert again.status_code == 409


async def test_a_declined_mention_never_runs_and_a_safe_agent_never_asks(
        client, agents) -> None:
    await admin_agent("sap-reader")
    await admin_agent("expert", safe=True)
    cid = await channel(client, agents=("sap-reader", "expert"))
    mid = (await say(client, cid, "@sap-reader and @expert")).json()["mentions"][0]["id"]
    await settle(cid)
    assert [c["agent"] for c in agents.calls] == ["expert"]
    r = await client.post(f"{CH}/{cid}/mentions/{mid}/confirm", json={"run": False})
    assert r.status_code == 200 and r.json()["status"] == "declined"
    await settle(cid)
    assert [c["agent"] for c in agents.calls] == ["expert"]
    assert cr._chains == {}


# --- hand-offs ----------------------------------------------------------------------

async def test_an_answer_hands_off_in_the_same_chain(client, agents) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    agents.answers = {"helper": ["Over to @analyst and me @helper."]}
    await say(client, cid, "@helper start", user=BOB)
    await settle(cid)
    assert [c["agent"] for c in agents.calls] == ["helper", "analyst"]
    second = agents.calls[1]
    assert second["principal"] == BOB and second["jwt"] == f"jwt-of-{BOB}"
    assert 'author="helper" kind="agent">\nOver to @analyst' in second["prompt"]
    rows = await mentions(cid)
    assert [(m.agent_name, m.depth, m.status) for m in rows] == [
        ("helper", 0, "done"), ("analyst", 1, "done")]
    assert rows[0].chain_id == rows[1].chain_id and rows[1].requested_by == BOB
    # Who handed it on, from which answer, after which person's message.
    listed = (await client.get(f"{CH}/{cid}/mentions")).json()
    person_message = (await messages(cid))[0].id
    assert (listed[0]["parent_mention_id"], listed[0]["handed_off_by"],
            listed[0]["origin_message_id"]) == (None, None, person_message)
    assert (listed[1]["parent_mention_id"], listed[1]["handed_off_by"],
            listed[1]["origin_message_id"]) == (rows[0].id, "helper", person_message)


async def test_at_most_five_hand_offs_then_a_note(client, agents) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    agents.answers = {"helper": ["@analyst yours"], "analyst": ["@helper yours"]}
    await say(client, cid, "@helper go")
    await settle(cid)
    assert len(agents.calls) == cr.MAX_DEPTH + 1
    assert [m.depth for m in await mentions(cid)] == list(range(cr.MAX_DEPTH + 1))
    last = (await messages(cid))[-1]
    assert last.author_kind == "agent" and last.content.startswith("Not handed on to ")
    assert "at most 5 hand-offs" in last.content


# --- re-checks per turn -------------------------------------------------------------

async def test_an_advanced_agent_does_not_answer_in_a_basic_channel(client, agents) -> None:
    await plain_agent("expert", tier="advanced")
    await known(ALICE, BOB, CAROL, advanced=True)
    cid = (await make(client))["id"]
    await client.post(f"{CH}/{cid}/members", json={"principal": BOB})
    assert (await client.post(f"{CH}/{cid}/agents", json={"name": "expert"})).status_code == 200
    await known(BOB)  # Bob lost advanced access since
    await say(client, cid, "@expert help")
    await settle(cid)
    assert agents.calls == []
    [row] = await mentions(cid)
    assert (row.status, row.error) == ("skipped", "advanced_access")
    note = (await messages(cid))[-1]
    assert note.content == cr.NOTE_ADVANCED and note.mention_id == row.id


async def test_a_removed_agent_and_a_departed_requester_are_skipped(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    agents.gate = asyncio.Event()
    await say(client, cid, "@helper one")
    await asyncio.wait_for(agents.started.wait(), 5)
    await say(client, cid, "@helper two", user=BOB)
    await say(client, cid, "@helper three")
    async with SessionLocal() as s:
        await s.execute(ChatChannelMember.__table__.delete().where(
            ChatChannelMember.principal == BOB))
        await s.commit()
    async with SessionLocal() as s:
        await s.execute(ChatChannelAgent.__table__.delete())
        await s.commit()
    agents.gate.set()
    await settle(cid)
    rows = await mentions(cid)
    assert [(m.status, m.error) for m in rows] == [
        ("done", None), ("skipped", "not_a_member"), ("skipped", "agent_unavailable")]
    assert len(agents.calls) == 1


async def test_an_expired_token_fails_the_mention(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() - 5}).encode()).decode()
    agents.gate = asyncio.Event()
    await say(client, cid, "@helper first")
    await asyncio.wait_for(agents.started.wait(), 5)
    await say(client, cid, "@helper second")
    [chain_id] = [m.chain_id for m in await mentions(cid) if m.status == "queued"]
    cr._chains[chain_id].identity.jwt = f"h.{payload.rstrip('=')}.s"
    agents.gate.set()
    await settle(cid)
    assert [(m.status, m.error) for m in await mentions(cid)] == [
        ("done", None), ("failed", "credential_required")]
    assert (await messages(cid))[-1].content == cr.NOTE_EXPIRED


async def test_the_startup_sweep_fails_every_open_mention(client, agents) -> None:
    await admin_agent("sap-reader")
    cid = await channel(client, agents=("sap-reader",))
    await say(client, cid, "@sap-reader x")
    await settle(cid)
    async with SessionLocal() as s:
        s.add(ChatChannelMention(conversation_id=cid, message_id="m", agent_name="helper",
                                 requested_by=ALICE, chain_id="c", status="queued"))
        s.add(ChatChannelMention(conversation_id=cid, message_id="m", agent_name="helper",
                                 requested_by=ALICE, chain_id="c", status="done"))
        await s.commit()
    assert await cr.sweep_at_startup() == 2
    assert sorted((m.status, m.error) for m in await mentions(cid)) == [
        ("done", None), ("failed", "interrupted"), ("failed", "interrupted")]


# --- files, read marker, stream ------------------------------------------------------

async def test_members_download_channel_files_through_the_channel_route(
        client, agents) -> None:
    cid = await channel(client, agents=())
    other = (await make(client, name="Other"))["id"]
    r = await say(client, cid, "the screenshot", files={"files": ("shot.png", PNG, "image/png")})
    assert r.status_code == 201, r.text
    [f] = r.json()["message"]["files"]
    assert f["url"] == f"/chat/api/channels/{cid}/files/{f['id']}"
    got = await client.get(f["url"], headers=as_(BOB))
    assert got.status_code == 200 and got.content == PNG
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cache-control"] == "private, no-store"
    assert got.headers["content-disposition"].startswith("attachment;")
    inline = await client.get(f["url"], params={"inline": 1}, headers=as_(BOB))
    assert inline.headers["content-disposition"].startswith("inline;")
    assert (await client.get(f["url"], headers=as_(CAROL))).status_code == 404
    assert (await client.get(f"{CH}/{other}/files/{f['id']}")).status_code == 404
    # The chat's own route stays the uploader's.
    assert (await client.get(f"/chat/api/files/{f['id']}", headers=as_(BOB))).status_code == 404
    listed = (await client.get(f"{CH}/{cid}/messages", headers=as_(BOB))).json()
    assert listed[-1]["files"][0]["url"] == f["url"]


async def test_an_upload_reaches_the_agent_of_its_message(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    await say(client, cid, "@helper look", files={"files": ("shot.png", PNG, "image/png")})
    await settle(cid)
    [call] = agents.calls
    assert len(call["binary"]) == 1 and call["binary"][0].data == PNG


async def test_read_moves_the_marker_forward_only(client, agents) -> None:
    cid = await channel(client, agents=())
    for text in ("one", "two", "three"):
        await say(client, cid, text)
    listed = (await client.get(CH, headers=as_(BOB))).json()
    assert listed[0]["unread"] == 3
    r = await client.post(f"{CH}/{cid}/read", json={"position": 2}, headers=as_(BOB))
    assert r.status_code == 200 and r.json() == {"position": 2}
    assert (await client.get(CH, headers=as_(BOB))).json()[0]["unread"] == 1
    back = await client.post(f"{CH}/{cid}/read", json={"position": 1}, headers=as_(BOB))
    assert back.json() == {"position": 2}
    far = await client.post(f"{CH}/{cid}/read", json={"position": 99}, headers=as_(BOB))
    assert far.json() == {"position": 3}
    async with SessionLocal() as s:
        row = (await s.execute(select(ChatChannelMember).where(
            ChatChannelMember.principal == BOB))).scalar_one()
        assert row.last_read_at is not None
    for bad in ({"position": -1}, {"position": True}, {"position": "2"}, {}):
        assert (await client.post(f"{CH}/{cid}/read", json=bad,
                                  headers=as_(BOB))).status_code == 422
    # A poster has read their own message.
    assert (await client.get(CH)).json()[0]["unread"] == 0
    assert (await client.post(f"{CH}/{cid}/read", json={"position": 1},
                              headers=as_(CAROL))).status_code == 404


async def test_the_stream_and_the_mentions_are_for_members_only(client, agents) -> None:
    cid = await channel(client, agents=())
    for url in (f"{CH}/{cid}/stream", f"{CH}/{cid}/mentions"):
        assert (await client.get(url, headers=as_(CAROL))).status_code == 404
    r = await client.post(f"{CH}/{cid}/mentions/nope/confirm", json={"run": True})
    assert r.status_code == 404


async def test_a_late_subscriber_gets_the_running_turn_so_far(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    agents.gate = asyncio.Event()
    await say(client, cid, "@helper go")
    await asyncio.wait_for(agents.started.wait(), 5)
    for _ in range(50):
        if live._live.get(cid):
            break
        await asyncio.sleep(0.01)
    late_sub = live.subscribe(cid, BOB)
    late = late_sub.queue
    agents.gate.set()
    await settle(cid)
    got = []
    while not late.empty():
        got.append(late.get_nowait())
    assert any(e == "done" for e, _ in got)
    assert all(d.get("mention_id") for e, d in got if e not in ("message", "mention"))
    live.unsubscribe(cid, late_sub)


# --- bounds on waiting mentions, the sweep -----------------------------------------

async def awaiting(client, cid: str, n: int, user: str = ALICE) -> None:
    for i in range(n):
        await say(client, cid, f"@sap-reader request {i}", user=user)
    await settle(cid)


async def test_a_peer_acting_as_the_user_needs_a_confirmation(client, agents) -> None:
    await admin_agent("sap-reader")  # jwt
    await plain_agent("helper")
    async with SessionLocal() as s:
        await s.execute(update(AgentConfig).where(AgentConfig.name == "helper")
                        .values(peers_json=json.dumps(["sap-reader"])))
        await s.commit()
    cid = await channel(client)
    await say(client, cid, "@helper look it up")
    await settle(cid)
    assert agents.calls == [] and (await mentions(cid))[0].status == "awaiting_confirm"


async def test_at_most_five_waiting_per_person_and_twenty_per_channel(
        client, agents, monkeypatch) -> None:
    await admin_agent("sap-reader")
    cid = await channel(client, agents=("sap-reader",))
    await awaiting(client, cid, cr.MAX_WAITING_PER_PERSON + 1)
    rows = await mentions(cid)
    assert [m.status for m in rows] == ["awaiting_confirm"] * 5 + ["skipped"]
    assert rows[-1].error == "too_many_waiting"
    assert (await messages(cid))[-1].content == cr.NOTE_TOO_MANY_MINE
    monkeypatch.setattr(cr, "MAX_WAITING_PER_CHANNEL", 6)
    await awaiting(client, cid, 2, user=BOB)
    rows = await mentions(cid)
    assert [m.status for m in rows[-2:]] == ["awaiting_confirm", "skipped"]
    assert (await messages(cid))[-1].content == cr.NOTE_TOO_MANY
    assert agents.calls == []


async def test_the_sweep_expires_long_waits_and_expired_tokens(client, agents) -> None:
    await admin_agent("sap-reader")
    await plain_agent("helper")
    cid = await channel(client, agents=("sap-reader", "helper"))
    await awaiting(client, cid, 2)
    first, second = await mentions(cid)
    assert first.waiting_since is not None
    async with SessionLocal() as s:
        await s.execute(update(ChatChannelMention).where(ChatChannelMention.id == first.id)
                        .values(waiting_since=store.utcnow() - timedelta(hours=2)))
        await s.commit()
    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() - 5}).encode()).decode()
    cr._chains[second.chain_id].identity.jwt = f"h.{payload.rstrip('=')}.s"
    await cr.sweep_once()
    rows = {m.id: m for m in await mentions(cid)}
    assert (rows[first.id].status, rows[first.id].error) == ("failed", "credential_required")
    assert (rows[second.id].status, rows[second.id].error) == ("failed", "credential_required")
    listed = {m["id"]: m for m in (await client.get(f"{CH}/{cid}/mentions")).json()}
    assert listed[first.id]["error"] == "credential_required"
    assert second.chain_id not in cr._chains and first.chain_id not in cr._chains
    notes = [m.content for m in await messages(cid) if m.author_kind == "agent"]
    assert notes == [cr.NOTE_EXPIRED, cr.NOTE_EXPIRED]
    # A confirmation that comes too late is refused.
    r = await client.post(f"{CH}/{cid}/mentions/{first.id}/confirm", json={"run": True})
    assert r.status_code == 409 and cr._confirmed == set()


async def test_the_sweep_restarts_a_channel_without_a_worker(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    r = await say(client, cid, "@helper hello")
    await settle(cid)
    chain = (await mentions(cid))[0].chain_id
    cr._chains[chain] = cr.Chain(cr.Identity(ALICE, None, None, None))
    async with SessionLocal() as s:
        s.add(ChatChannelMention(conversation_id=cid, message_id=r.json()["message"]["id"],
                                 agent_name="helper", requested_by=ALICE, chain_id=chain,
                                 status="queued"))
        await s.commit()
    assert cid not in cr._workers
    await cr.sweep_once()
    await settle(cid)
    assert [m.status for m in await mentions(cid)] == ["done", "done"]
    assert len(agents.calls) == 2


async def test_a_confirmation_is_dropped_on_every_final_path(client, agents) -> None:
    await admin_agent("sap-reader")
    cid = await channel(client, agents=("sap-reader",))
    await awaiting(client, cid, 1)
    [m] = await mentions(cid)
    async with SessionLocal() as s:
        await s.execute(ChatChannelAgent.__table__.delete())
        await s.commit()
    r = await client.post(f"{CH}/{cid}/mentions/{m.id}/confirm", json={"run": True})
    assert r.status_code == 200
    await settle(cid)
    assert (await mentions(cid))[0].status == "skipped"
    assert cr._confirmed == set() and cr._chains == {}


async def test_removing_or_leaving_closes_that_persons_streams(client, agents) -> None:
    cid = await channel(client, members=(BOB, CAROL), agents=())
    bob, carol, alice = (live.subscribe(cid, p) for p in (BOB, CAROL, ALICE))
    assert (await client.delete(f"{CH}/{cid}/members/{BOB}")).status_code == 204
    assert bob.closed and not carol.closed and not alice.closed
    assert (await client.post(f"{CH}/{cid}/leave", headers=as_(CAROL))).status_code == 204
    assert carol.closed and not alice.closed
    live.unsubscribe(cid, alice)


async def test_the_wait_counts_from_when_the_mention_started_waiting(client, agents) -> None:
    await admin_agent("sap-reader")
    cid = await channel(client, agents=("sap-reader",))
    await awaiting(client, cid, 1)
    [m] = await mentions(cid)
    async with SessionLocal() as s:  # queued for long before it started to wait
        await s.execute(update(ChatChannelMention).where(ChatChannelMention.id == m.id)
                        .values(created_at=store.utcnow() - timedelta(hours=3)))
        await s.commit()
    await cr.sweep_once()
    assert (await mentions(cid))[0].status == "awaiting_confirm"


async def test_a_skipped_mention_answers_its_error(client, agents) -> None:
    await admin_agent("sap-reader")
    cid = await channel(client, agents=("sap-reader",))
    await awaiting(client, cid, cr.MAX_WAITING_PER_PERSON + 1)
    last = (await client.get(f"{CH}/{cid}/mentions")).json()[-1]
    assert (last["status"], last["error"]) == ("skipped", "too_many_waiting")
    assert all(m["error"] is None for m in (await client.get(f"{CH}/{cid}/mentions")).json()[:-1])


async def test_a_worker_that_takes_the_mention_right_after_the_commit_finds_its_chain(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    real = cq.message_out

    async def worker_first(db, c, mid):
        cr._pending.add(c)  # a worker already running takes the new mention now
        await cr._work(c)
        return await real(db, c, mid)

    monkeypatch.setattr(cq, "message_out", worker_first)
    await say(client, cid, "@helper look", files={"files": ("shot.png", PNG, "image/png")})
    monkeypatch.setattr(cq, "message_out", real)
    [m] = await mentions(cid)
    assert (m.status, m.error) == ("done", None)
    [call] = agents.calls
    assert len(call["binary"]) == 1 and call["binary"][0].data == PNG


async def test_stop_forgets_the_tasks_of_a_loop_that_is_gone() -> None:
    """A sweeper and a worker left by an event loop that has since closed (an
    earlier test's, which started the app's lifespan) are forgotten, not
    awaited: on Python 3.11 ``asyncio.gather`` of a done task schedules its
    callback on that task's loop and raised "Event loop is closed"."""
    async def started_elsewhere() -> None:
        cr.start()
        cr._workers["c-old"] = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        await asyncio.sleep(0)

    await asyncio.to_thread(asyncio.run, started_elsewhere())  # cancels both, then closes
    assert cr._sweeper is not None and cr._sweeper.done()
    await cr.stop()
    assert cr._sweeper is None and cr._workers == {}
