"""Team channel limits and lifecycle (``agents/webchat/channel_runner.py``,
``channel_queue.py``, ``channel_routes.py``, ``channel_live.py``): the
hand-off count per chain, the turn deadline and the cancel route, message
paging, the bound on open mentions, uploads held as file ids, the chat file
routes against channel files, and the smaller fixes of the review of
2026-12-20.

Same harness as ``tests/test_webchat_channel_runner.py`` (its fixtures are
imported).

Run:  .venv/bin/python -m pytest tests/test_webchat_channel_limits.py -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from sqlalchemy import delete, select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agents import auth  # noqa: E402
from agents.auth import current_claims, current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    ChatChannelMention,
    ChatConversation,
    ChatFile,
    ChatKnownUser,
    ChatMessage,
    SessionLocal,
)
from agents.webchat import channel_live as live  # noqa: E402
from agents.webchat import channel_queue as cq  # noqa: E402
from agents.webchat import channel_routes, run, store  # noqa: E402
from agents.webchat import channel_runner as cr  # noqa: E402
from tests import test_webchat_channel_runner as harness  # noqa: E402
from tests.test_webchat_channel_routes import (  # noqa: E402
    ALICE,
    BOB,
    CAROL,
    CH,
    CLAIMS,
    FakeValidator,
    admin_agent,
    as_,
    known,
)
from tests.test_webchat_channel_runner import (  # noqa: E402
    PNG,
    channel,
    mentions,
    messages,
    plain_agent,
    say,
    settle,
)

# The runner suite's fixtures, used here by name.
_clean = harness._clean
agents = harness.agents
client = harness.client

API = "/chat/api"


async def wait_status(cid: str, status: str, n: int = 1) -> None:
    for _ in range(500):
        if sum(m.status == status for m in await mentions(cid)) >= n:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"no {status} mention")


# --- M1: hand-offs per chain ---------------------------------------------------------

async def test_hand_offs_are_counted_per_chain_not_only_by_depth(
        client, agents, monkeypatch) -> None:
    names = ("helper", "analyst", "expert", "sap-reader")
    for name in names:
        await plain_agent(name)
    cid = await channel(client, agents=names)
    monkeypatch.setattr(cr, "MAX_DEPTH", 2)  # without the count: 3 + 9 hand-offs
    everyone = " ".join(f"@{n}" for n in names)
    agents.answers = {n: [f"{everyone} over to you"] for n in names}
    await say(client, cid, "@helper start", user=BOB)
    await settle(cid)
    rows = await mentions(cid)
    handoffs = [m for m in rows if m.depth > 0]
    assert len(handoffs) == cr.MAX_HANDOFFS == 5
    assert len(agents.calls) == 6
    assert {m.chain_id for m in rows} == {rows[0].chain_id}
    notes = [m.content for m in await messages(cid)
             if m.author_kind == "agent" and m.content.startswith("Not handed on to ")]
    assert notes and all("at most 5 hand-offs" in n for n in notes)


# --- M2: deadline and cancel -----------------------------------------------------------

async def test_a_turn_past_its_deadline_is_stopped_and_the_channel_goes_on(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    monkeypatch.setattr(cr, "TURN_SECONDS", 0.3)
    agents.gate = asyncio.Event()  # never set: the turn hangs
    await say(client, cid, "@helper hang", user=BOB)
    await settle(cid)
    [row] = await mentions(cid)
    assert (row.status, row.error) == ("failed", "timeout")
    rows = await messages(cid)
    answer = next(m for m in rows if m.mention_id == row.id and m.author_kind == "agent"
                  and m.content != cr.NOTE_TIMEOUT)
    assert answer.status == "canceled"
    assert rows[-1].content == cr.NOTE_TIMEOUT and rows[-1].mention_id == row.id
    async with SessionLocal() as s:
        assert (await s.get(ChatConversation, cid)).status == "idle"
    agents.gate.set()
    await say(client, cid, "@helper again", user=BOB)
    await settle(cid)
    assert [m.status for m in await mentions(cid)] == ["failed", "done"]


async def test_the_requester_or_the_owner_cancels_a_mention(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client, members=(BOB, CAROL))
    agents.gate = asyncio.Event()
    first = (await say(client, cid, "@helper one", user=BOB)).json()["mentions"][0]["id"]
    second = (await say(client, cid, "@helper two", user=BOB)).json()["mentions"][0]["id"]
    await asyncio.wait_for(agents.started.wait(), 5)

    def url(mid: str) -> str:
        return f"{CH}/{cid}/mentions/{mid}/cancel"

    # A member who neither asked nor owns the channel, and a stranger: 404.
    assert (await client.post(url(first), headers=as_(CAROL))).status_code == 404
    assert (await client.post(url("nope"), headers=as_(BOB))).status_code == 404
    # The person who asked drops a queued mention.
    r = await client.post(url(second), headers=as_(BOB))
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["status"], r.json()["error"]) == (
        second, "failed", "canceled")
    # The owner stops the running turn.
    assert (await client.delete(f"{CH}/{cid}")).status_code == 409
    r = await client.post(url(first), headers=as_(ALICE))
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["error"]) == ("failed", "canceled")
    await settle(cid)
    assert [(m.status, m.error) for m in await mentions(cid)] == [
        ("failed", "canceled"), ("failed", "canceled")]
    assert len(agents.calls) == 1
    # A final mention: 409.
    again = await client.post(url(first), headers=as_(BOB))
    assert again.status_code == 409 and again.json()["detail"] == cr.NOT_OPEN
    assert cr._chains == {}
    async with SessionLocal() as s:
        assert (await s.get(ChatConversation, cid)).status == "idle"
    assert (await client.delete(f"{CH}/{cid}")).status_code == 204


async def test_cancel_drops_a_mention_that_waits_for_a_confirmation(client, agents) -> None:
    await admin_agent("sap-reader")  # acts as the user: waits
    cid = await channel(client, agents=("sap-reader",))
    mid = (await say(client, cid, "@sap-reader read", user=BOB)).json()["mentions"][0]["id"]
    await settle(cid)
    assert (await mentions(cid))[0].status == "awaiting_confirm"
    r = await client.post(f"{CH}/{cid}/mentions/{mid}/cancel", headers=as_(BOB))
    assert r.status_code == 200 and (r.json()["status"], r.json()["error"]) == (
        "failed", "canceled")
    assert agents.calls == [] and cr._chains == {}


# --- M3: paging -------------------------------------------------------------------------

async def test_messages_answer_the_newest_page_and_page_back(client, agents) -> None:
    cid = await channel(client, agents=())
    async with SessionLocal() as s:
        s.add_all([ChatMessage(conversation_id=cid, position=p, role="user",
                               content=f"m{p}", status="done", author_kind="person",
                               author=ALICE, author_name="Alice") for p in range(1, 451)])
        await s.commit()

    async def positions(**params) -> list[int]:
        r = await client.get(f"{CH}/{cid}/messages", params=params)
        assert r.status_code == 200, r.text
        return [m["position"] for m in r.json()]

    assert await positions() == list(range(251, 451))
    assert await positions(before=251) == list(range(51, 251))
    assert await positions(before=51) == list(range(1, 51))
    assert await positions(after=0) == list(range(1, 201))
    assert await positions(after=400) == list(range(401, 451))
    for bad in ({"before": 0}, {"before": -1}, {"after": 1, "before": 10}):
        assert (await client.get(f"{CH}/{cid}/messages", params=bad)).status_code == 422


# --- M4: memory and open mentions ------------------------------------------------------

async def test_a_chain_keeps_file_ids_and_a_gone_file_is_a_note(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    agents.gate = asyncio.Event()
    await say(client, cid, "@helper first")
    await asyncio.wait_for(agents.started.wait(), 5)
    r = await say(client, cid, "@helper look", files={"files": ("shot.png", PNG, "image/png")})
    body = r.json()
    [fid] = [f["id"] for f in body["message"]["files"]]
    chain = cr._chains[(await mentions(cid))[-1].chain_id]
    assert chain.files == {body["message"]["id"]: [fid]}
    assert not hasattr(chain, "uploads")
    async with SessionLocal() as s:
        await s.execute(delete(ChatFile).where(ChatFile.id == fid))
        await s.commit()
    agents.gate.set()
    await settle(cid)
    assert [m.status for m in await mentions(cid)] == ["done", "done"]
    assert agents.calls[1]["binary"] == []
    contents = [m.content for m in await messages(cid)]
    assert cr.NOTE_FILE_GONE in contents


async def test_open_mentions_are_capped_per_person_and_per_channel(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    agents.gate = asyncio.Event()
    for i in range(cq.MAX_OPEN_PER_PERSON):
        assert (await say(client, cid, f"@helper {i}")).status_code == 201
    over = await say(client, cid, "@helper one too many")
    assert over.status_code == 201
    [m] = over.json()["mentions"]
    assert (m["status"], m["error"]) == ("skipped", "too_many_open")
    await asyncio.sleep(0.05)
    assert cr.NOTE_TOO_MANY_OPEN_MINE in [x.content for x in await messages(cid)]
    monkeypatch.setattr(cq, "MAX_OPEN_PER_CHANNEL", cq.MAX_OPEN_PER_PERSON + 2)
    states = []
    for i in range(3):
        states += [x["status"] for x in (await say(client, cid, f"@helper b{i}",
                                                   user=BOB)).json()["mentions"]]
    assert states == ["queued", "queued", "skipped"]
    await asyncio.sleep(0.05)
    assert cr.NOTE_TOO_MANY_OPEN in [x.content for x in await messages(cid)]
    agents.gate.set()
    await settle(cid)
    assert len(agents.calls) == cq.MAX_OPEN_PER_PERSON + 2


# --- minors -----------------------------------------------------------------------------

async def test_chat_file_routes_never_serve_a_channel_file(client, agents) -> None:
    cid = await channel(client, agents=())
    r = await say(client, cid, "notes", files={"files": ("notes.txt", b"hello", "text/plain")})
    [f] = r.json()["message"]["files"]
    for path in (f"{API}/files/{f['id']}", f"{API}/files/{f['id']}/preview"):
        assert (await client.get(path, headers=as_(ALICE))).status_code == 404
    url = f"{CH}/{cid}/files/{f['id']}/preview"
    got = await client.get(url, headers=as_(BOB))
    assert got.status_code == 200, got.text
    assert got.json()["kind"] == "text" and got.headers["cache-control"] == "private, no-store"
    assert (await client.get(url, headers=as_(CAROL))).status_code == 404
    shot = (await say(client, cid, "shot", files={"files": ("s.png", PNG, "image/png")})
            ).json()["message"]["files"][0]
    inline = (await client.get(f"{CH}/{cid}/files/{shot['id']}/preview",
                               headers=as_(BOB))).json()
    assert inline["kind"] == "inline"
    assert inline["url"] == f"{CH}/{cid}/files/{shot['id']}?inline=1"


async def test_posting_and_the_stream_refresh_the_callers_advanced_flag(
        client, agents) -> None:
    cid = await channel(client, agents=())
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = FakeValidator(), True
    try:
        await known(BOB, advanced=True)  # Bob's developer role was withdrawn since
        assert (await say(client, cid, "hello", user=BOB)).status_code == 201
        async with SessionLocal() as s:
            assert (await s.get(ChatKnownUser, BOB)).advanced == 0
        await known(BOB, advanced=True)
        tokens = (current_principal.set(BOB), current_jwt.set("jwt"),
                  current_claims.set(CLAIMS[BOB]))
        try:
            response = await channel_routes.channel_stream(cid)
        finally:
            current_claims.reset(tokens[2])
            current_jwt.reset(tokens[1])
            current_principal.reset(tokens[0])
        await response.body_iterator.aclose()
        async with SessionLocal() as s:
            assert (await s.get(ChatKnownUser, BOB)).advanced == 0
    finally:
        auth._validator, auth._validator_checked = saved


async def test_a_second_confirmation_does_not_undo_the_first(
        client, agents, monkeypatch) -> None:
    await admin_agent("sap-reader")
    cid = await channel(client, agents=("sap-reader",))
    mid = (await say(client, cid, "@sap-reader read")).json()["mentions"][0]["id"]
    await settle(cid)
    real_wake = cr.wake
    monkeypatch.setattr(cr, "wake", lambda c: None)
    url = f"{CH}/{cid}/mentions/{mid}/confirm"
    assert (await client.post(url, json={"run": True})).status_code == 200
    assert (await client.post(url, json={"run": True})).status_code == 409
    real_wake(cid)
    await settle(cid)
    assert (await mentions(cid))[0].status == "done"
    assert len(agents.calls) == 1


def test_the_mention_queue_is_indexed_for_the_sweep_and_the_chain() -> None:
    indexed = {tuple(c.name for c in ix.columns)
               for ix in ChatChannelMention.__table__.indexes}
    assert ("status",) in indexed and ("chain_id",) in indexed


def test_the_live_log_keeps_only_what_is_replayed() -> None:
    log = live.live_log("c-bound")
    try:
        for i in range(live.REPLAYED + 100):
            log.append(("text", {"i": i}))
        assert len(live._live["c-bound"]) == live.REPLAYED
        sub = live.subscribe("c-bound", ALICE)
        assert sub.queue.qsize() == live.REPLAYED
        assert sub.queue.get_nowait()[1]["i"] == 100
        live.unsubscribe("c-bound", sub)
    finally:
        live.end_live_log("c-bound", log)


async def test_a_channel_turn_stores_no_model_messages(client, agents) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    await say(client, cid, "@helper hi")
    await settle(cid)
    async with SessionLocal() as s:
        rows = (await s.execute(select(ChatMessage).where(
            ChatMessage.conversation_id == cid, ChatMessage.author_kind == "agent"))
        ).scalars().all()
    assert rows and all(r.model_json is None for r in rows)


async def test_a_queued_mention_cannot_be_confirmed_in_advance(client, agents) -> None:
    """A confirmation is an answer to a mention that waits: one sent for a
    mention the worker has not judged yet is refused and leaves nothing."""
    await admin_agent("sap-reader")
    await plain_agent("helper")
    cid = await channel(client, agents=("helper", "sap-reader"))
    agents.gate = asyncio.Event()
    await say(client, cid, "@helper first")
    await asyncio.wait_for(agents.started.wait(), 5)
    mid = (await say(client, cid, "@sap-reader read")).json()["mentions"][0]["id"]
    r = await client.post(f"{CH}/{cid}/mentions/{mid}/confirm", json={"run": True})
    assert r.status_code == 409 and mid not in cr._confirmed
    agents.gate.set()
    await settle(cid)
    async with SessionLocal() as s:
        row = await s.get(ChatChannelMention, mid)
    assert row.status == "awaiting_confirm"
    async with SessionLocal() as s:
        await s.execute(update(ChatChannelMention).where(ChatChannelMention.id == mid)
                        .values(status="declined"))
        await s.commit()


# --- round 2: deadline and cancel edge cases, posting notes, stream bounds -------------

def slow_store(monkeypatch, seconds: float, times: int = 1) -> None:
    """The first ``times`` turn stores take ``seconds`` (a turn that is
    storing itself when its deadline fires)."""
    real = store.finish_turn
    left = [times]

    async def finish(db, **kw):
        if left[0] > 0:
            left[0] -= 1
            await asyncio.sleep(seconds)
        return await real(db, **kw)

    monkeypatch.setattr(store, "finish_turn", finish)


async def test_a_turn_that_stores_done_after_the_deadline_keeps_its_outcome(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    monkeypatch.setattr(cr, "TURN_SECONDS", 0.3)
    slow_store(monkeypatch, 0.6)  # the deadline fires while the answer is stored
    agents.answers = {"helper": ["Over to @analyst."]}
    await say(client, cid, "@helper go", user=BOB)
    await settle(cid)
    rows = await mentions(cid)
    assert [(m.agent_name, m.status, m.error) for m in rows] == [
        ("helper", "done", None), ("analyst", "done", None)]
    assert cr.NOTE_TIMEOUT not in [m.content for m in await messages(cid)]


async def test_later_mentions_wait_for_a_turn_that_is_slow_to_stop(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    monkeypatch.setattr(cr, "TURN_SECONDS", 0.3)
    monkeypatch.setattr(cr, "STOP_WAIT_SECONDS", 0.05)
    slow_store(monkeypatch, 0.6)  # the stopped turn takes long to store itself
    agents.gate = asyncio.Event()  # helper hangs until its deadline
    await say(client, cid, "@helper hang")
    await say(client, cid, "@analyst next")
    await asyncio.wait_for(agents.started.wait(), 5)
    await asyncio.sleep(0.35)
    agents.gate.set()
    await settle(cid)
    rows = await mentions(cid)
    assert [(m.agent_name, m.status, m.error) for m in rows] == [
        ("helper", "failed", "timeout"), ("analyst", "done", None)]


async def test_a_cancel_ends_the_whole_chain(client, agents) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    await plain_agent("expert")
    cid = await channel(client, agents=("helper", "analyst", "expert"))
    agents.answers = {"helper": ["Over to @expert."]}
    agents.gate = asyncio.Event()
    r = await say(client, cid, "@helper and @analyst", user=BOB)
    first, second = (m["id"] for m in r.json()["mentions"])
    await asyncio.wait_for(agents.started.wait(), 5)
    got = await client.post(f"{CH}/{cid}/mentions/{second}/cancel", headers=as_(BOB))
    assert got.status_code == 200 and got.json()["error"] == "canceled"
    agents.gate.set()
    await settle(cid)
    rows = await mentions(cid)
    assert [(m.agent_name, m.status, m.error) for m in rows] == [
        ("helper", "failed", "canceled"), ("analyst", "failed", "canceled")]
    assert [c["agent"] for c in agents.calls] == ["helper"]
    notes = [m.content for m in await messages(cid) if m.content == cr.NOTE_CHAIN_CANCELED]
    assert len(notes) == 1
    assert first in {m.id for m in rows} and cr._chains == {}


async def test_a_canceled_chain_takes_no_hand_offs(client, agents) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    async with SessionLocal() as s:
        s.add(ChatChannelMention(conversation_id=cid, message_id="m", agent_name="helper",
                                 requested_by=ALICE, chain_id="c1", status="failed",
                                 error="canceled"))
        await s.commit()
    async with SessionLocal() as s:
        made, left = await cq.enqueue_handoffs(s, cid, "m", ["analyst"], requested_by=ALICE,
                                               chain_id="c1", depth=1, max_handoffs=5)
    assert (made, left) == ([], [])


async def test_a_note_that_cannot_be_written_does_not_fail_the_post(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    monkeypatch.setattr(cq, "MAX_OPEN_PER_PERSON", 0)

    async def broken(*args, **kw):
        raise RuntimeError("database gone")

    monkeypatch.setattr(cq, "post_agent_note", broken)
    r = await say(client, cid, "@helper hi")
    assert r.status_code == 201, r.text
    assert r.json()["mentions"][0]["error"] == "too_many_open"


async def test_a_stream_ends_after_its_lifetime(monkeypatch) -> None:
    async def member(cid, principal):
        return True

    monkeypatch.setattr(live, "_still_member", member)
    monkeypatch.setattr(live, "PING_SECONDS", 0.05)
    monkeypatch.setattr(live, "MAX_STREAM_SECONDS", 0.2)
    frames = []

    async def read() -> None:
        async for frame in live.stream("c-life", ALICE):
            frames.append(frame)

    await asyncio.wait_for(read(), 5)
    assert frames and "c-life" not in live._subscribers


def test_at_most_five_streams_per_person_and_channel() -> None:
    subs = [live.subscribe("c-cap", ALICE) for _ in range(live.MAX_STREAMS_PER_PERSON + 1)]
    other = live.subscribe("c-cap", BOB)
    try:
        assert subs[0].closed and not any(s.closed for s in subs[1:])
        assert len(live._subscribers["c-cap"][ALICE]) == live.MAX_STREAMS_PER_PERSON
        assert not other.closed
    finally:
        live.close_channel("c-cap")


async def test_a_channel_name_over_120_characters_is_refused_not_cut(client, agents) -> None:
    long = "é" * 121  # counted in code points
    r = await client.post(CH, json={"name": long})
    assert r.status_code == 422 and r.json() == {"detail": channel_routes.NAME_TOO_LONG}
    exact = "é" * 120
    made = await client.post(CH, json={"name": exact})
    assert made.status_code == 201 and made.json()["name"] == exact
    cid = made.json()["id"]
    # Counted after it is made one line: collapsed whitespace does not count.
    spaced = await client.patch(f"{CH}/{cid}", json={"name": "a" + " " * 200 + "b"})
    assert spaced.status_code == 200 and spaced.json()["name"] == "a b"
    renamed = await client.patch(f"{CH}/{cid}", json={"name": long})
    assert renamed.status_code == 422 and renamed.json() == {
        "detail": channel_routes.NAME_TOO_LONG}


# --- round 3: a turn that does not stop, the live log, cancel, mentions, names ---------

def stubborn_store(monkeypatch, release: asyncio.Event) -> asyncio.Event:
    """The first turn store hangs and absorbs every cancel until ``release``
    is set (a turn whose task does not stop); the event answered is set once
    that store has written."""
    real = store.finish_turn
    first = [True]
    stored = asyncio.Event()

    async def finish(db, **kw):
        if not first[0]:
            return await real(db, **kw)
        first[0] = False
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        try:
            return await real(db, **kw)
        finally:
            stored.set()

    monkeypatch.setattr(store, "finish_turn", finish)
    return stored


async def test_a_turn_that_does_not_stop_is_given_up_after_rounds(
        client, agents, monkeypatch, caplog) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    monkeypatch.setattr(cr, "TURN_SECONDS", 0.2)
    monkeypatch.setattr(cr, "STOP_WAIT_SECONDS", 0.05)
    release = asyncio.Event()
    stored = stubborn_store(monkeypatch, release)
    caplog.set_level("WARNING", logger=cr.__name__)
    await say(client, cid, "@helper hang")
    await say(client, cid, "@analyst next")
    await settle(cid)
    rows = await mentions(cid)
    assert [(m.agent_name, m.status, m.error) for m in rows] == [
        ("helper", "failed", "timeout"), ("analyst", "done", None)]
    helper = rows[0]
    rounds = [r.getMessage() for r in caplog.records
              if "has not stopped" in r.getMessage()]
    assert len(rounds) == cr.STOP_ROUNDS
    assert all(cid in m and helper.id in m for m in rounds)
    gave_up = [r.getMessage() for r in caplog.records if "gave up" in r.getMessage()]
    assert len(gave_up) == 1 and cid in gave_up[0] and helper.id in gave_up[0]
    # The given-up answer is shown as ended, not running.
    answer = next(m for m in await messages(cid) if m.mention_id == helper.id
                  and m.author_kind == "agent" and m.content != cr.NOTE_TIMEOUT)
    assert answer.status == cr.GIVEN_UP_STATUS
    # A later turn holds the lock when the detached task ends at last: it
    # stores its message and leaves the lock alone.
    async with SessionLocal() as s:
        await s.execute(update(ChatConversation).where(ChatConversation.id == cid)
                        .values(status="running"))
        await s.commit()
    release.set()
    await asyncio.wait_for(stored.wait(), 5)
    async with SessionLocal() as s:
        assert (await s.get(ChatConversation, cid)).status == "running"
        await s.execute(update(ChatConversation).where(ChatConversation.id == cid)
                        .values(status="idle"))
        await s.commit()


async def test_a_canceled_turn_that_does_not_stop_is_given_up(
        client, agents, monkeypatch, caplog) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    monkeypatch.setattr(cr, "STOP_WAIT_SECONDS", 0.05)
    release = asyncio.Event()
    stored = stubborn_store(monkeypatch, release)
    agents.gate = asyncio.Event()
    caplog.set_level("WARNING", logger=cr.__name__)
    mid = (await say(client, cid, "@helper hang", user=BOB)).json()["mentions"][0]["id"]
    await asyncio.wait_for(agents.started.wait(), 5)
    r = await client.post(f"{CH}/{cid}/mentions/{mid}/cancel", headers=as_(BOB))
    assert r.status_code == 200 and r.json()["error"] == "canceled"
    agents.gate.set()
    await settle(cid)  # long before TURN_SECONDS: the cancel starts the rounds
    assert [(m.status, m.error) for m in await mentions(cid)] == [("failed", "canceled")]
    assert len([r for r in caplog.records if "has not stopped" in r.getMessage()]) == (
        cr.STOP_ROUNDS)
    async with SessionLocal() as s:
        assert (await s.get(ChatConversation, cid)).status == "idle"
    await say(client, cid, "@helper again", user=BOB)
    await settle(cid)
    assert [m.status for m in await mentions(cid)] == ["failed", "done"]
    release.set()
    await asyncio.wait_for(stored.wait(), 5)
    async with SessionLocal() as s:
        assert (await s.get(ChatConversation, cid)).status == "idle"


def test_the_live_log_merges_the_text_of_one_mention() -> None:
    log = live.live_log("c-merge")
    try:
        sent = []
        for i in range(live.REPLAYED * 3):
            data = {"delta": f"{i} ", "mention_id": "m1"}
            sent.append(data)
            live.log_event(log, "text", data)
        assert len(log) == 1
        assert log[0] == ("text", {"delta": "".join(f"{i} " for i in range(live.REPLAYED * 3)),
                                   "mention_id": "m1"})
        assert sent[0] == {"delta": "0 ", "mention_id": "m1"}  # what was sent is untouched
        live.log_event(log, "tool", {"name": "t", "mention_id": "m1"})
        live.log_event(log, "text", {"delta": "a", "mention_id": "m1"})
        live.log_event(log, "text", {"delta": "b", "mention_id": "m2"})
        live.log_event(log, "text", {"delta": "c", "mention_id": "m2"})
        assert [(e, d.get("delta")) for e, d in list(log)[1:]] == [
            ("tool", None), ("text", "a"), ("text", "bc")]
        sub = live.subscribe("c-merge", ALICE)
        assert sub.queue.qsize() == 4
        live.unsubscribe("c-merge", sub)
    finally:
        live.end_live_log("c-merge", log)


async def test_a_cancel_that_happened_is_answered_whatever_fails_after_it(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    await plain_agent("analyst")
    cid = await channel(client, agents=("helper", "analyst"))
    agents.gate = asyncio.Event()
    r = await say(client, cid, "@helper and @analyst", user=BOB)
    first, second = (m["id"] for m in r.json()["mentions"])
    await asyncio.wait_for(agents.started.wait(), 5)

    async def broken(*args, **kw):
        raise RuntimeError("database gone")

    monkeypatch.setattr(cr, "_note", broken)
    monkeypatch.setattr(cr, "_release_chain", broken)
    got = await client.post(f"{CH}/{cid}/mentions/{second}/cancel", headers=as_(BOB))
    assert got.status_code == 200, got.text
    assert (got.json()["id"], got.json()["error"]) == (second, "canceled")
    monkeypatch.setattr(cq, "open_in_chain_rows", broken)
    agents.gate.set()
    await settle(cid)
    assert {(m.status, m.error) for m in await mentions(cid)} == {("failed", "canceled")}
    assert first


def test_mentions_are_found_after_characters_whose_case_fold_is_longer() -> None:
    from agents.webchat.channel_rules import parse_mentions

    assert parse_mentions("straße @helper", ["helper"]) == ["helper"]
    assert parse_mentions("ﬁx @Helper now", ["helper"]) == ["helper"]
    assert parse_mentions("ßß @HELPER, @analyst", ["helper", "analyst"]) == [
        "helper", "analyst"]
    assert parse_mentions("ﬁx @helperx", ["helper"]) == []


async def test_a_channel_name_is_counted_in_utf16_units(client, agents) -> None:
    astral = "\U0001d49c"  # two UTF-16 units, one code point
    r = await client.post(CH, json={"name": astral * 61})
    assert r.status_code == 422 and r.json() == {"detail": channel_routes.NAME_TOO_LONG}
    made = await client.post(CH, json={"name": astral * 60})
    assert made.status_code == 201 and made.json()["name"] == astral * 60
    renamed = await client.patch(f"{CH}/{made.json()['id']}", json={"name": "a" + astral * 60})
    assert renamed.status_code == 422


# --- round 4: a turn's store survives repeated cancels --------------------------------

async def test_a_slow_store_keeps_the_answer_through_the_stop_rounds(
        client, agents, monkeypatch) -> None:
    await plain_agent("helper")
    cid = await channel(client)
    monkeypatch.setattr(cr, "TURN_SECONDS", 0.3)
    monkeypatch.setattr(cr, "STOP_WAIT_SECONDS", 0.05)
    slow_store(monkeypatch, 0.5)  # several cancels land while the answer is stored
    await say(client, cid, "@helper go", user=BOB)
    await settle(cid)
    [row] = await mentions(cid)
    assert (row.status, row.error) == ("done", None)
    answer = next(m for m in await messages(cid)
                  if m.mention_id == row.id and m.author_kind == "agent")
    assert (answer.status, answer.content) == ("done", "helper answers.")


def _bare_turn() -> run.Turn:
    return run.Turn(conversation_id="c-finish", assistant_message_id="m-finish",
                    principal=ALICE)


async def _cancel_finish(monkeypatch, cancels: int) -> tuple[run.Turn, list[str]]:
    seen: list[str] = []
    started = asyncio.Event()

    async def finalize(turn, rec, **kw):
        started.set()
        await asyncio.sleep(0.2)
        seen.append(kw["status"])
        turn.finalized = True

    monkeypatch.setattr(run, "_finalize", finalize)
    turn = _bare_turn()
    queue = turn.subscribe()
    task = asyncio.ensure_future(run._finish(turn, None, status="done", content="x",
                                             model_json=None, error=None, title=None))
    await asyncio.wait_for(started.wait(), 5)
    for _ in range(cancels):
        task.cancel()
        await asyncio.sleep(0.02)
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the cancel was not raised after the store")
    events = []
    while not queue.empty():
        item = queue.get_nowait()
        if isinstance(item, tuple):
            events.append(item[0])
    return turn, seen + events


async def test_a_turns_store_survives_one_or_several_cancels(monkeypatch) -> None:
    for cancels in (1, 3):
        turn, seen = await _cancel_finish(monkeypatch, cancels)
        assert seen == ["done", "done"] and turn.closed and turn.finalized
