"""The live stream of a team channel (agents/webchat/channel_live.py)."""

from __future__ import annotations

import asyncio

import pytest

from agents.webchat import channel_live as live


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    async def member(cid, principal):
        return True

    monkeypatch.setattr(live, "_still_member", member)
    live._subscribers.clear()
    live._live.clear()
    yield
    live._subscribers.clear()
    live._live.clear()


async def _next(gen):
    # ``asyncio.timeout``, not ``asyncio.wait_for``: on Python 3.11
    # ``wait_for`` runs the awaitable in a task of its own, which starts one
    # loop step later, so after the tests' single ``sleep(0)`` the stream had
    # not subscribed yet and the broadcast reached nobody (3.12 rewrote
    # ``wait_for`` on top of ``timeout`` and awaits in the caller's task).
    async with asyncio.timeout(2):
        return await gen.__anext__()


async def test_frames_and_pings(monkeypatch) -> None:
    monkeypatch.setattr(live, "PING_SECONDS", 0.05)
    gen = live.stream("c1", "alice")
    first = asyncio.ensure_future(_next(gen))
    await asyncio.sleep(0)
    live.broadcast("c1", "mention", {"id": "n", "status": "queued"})
    assert (await first).startswith(b"event: mention\ndata: ")
    assert await _next(gen) == b": ping\n\n"
    await gen.aclose()
    assert live._subscribers == {}


async def test_nothing_is_subscribed_before_the_body_runs() -> None:
    gen = live.stream("c1", "alice")
    assert live._subscribers == {}
    await gen.aclose()
    assert live._subscribers == {}


async def test_a_removed_member_stream_ends_while_events_flow() -> None:
    alice = live.stream("c1", "alice")
    bob = live.stream("c1", "bob")
    a_next = asyncio.ensure_future(_next(alice))
    b_next = asyncio.ensure_future(_next(bob))
    await asyncio.sleep(0)
    live.broadcast("c1", "message", {"id": "m1"})
    await a_next
    await b_next
    live.broadcast("c1", "message", {"id": "m2"})  # queued for both
    live.close_member("c1", "alice")
    live.broadcast("c1", "message", {"id": "m3"})
    with pytest.raises(StopAsyncIteration):
        await _next(alice)  # nothing more, not even what was queued
    assert b"m2" in await _next(bob) and b"m3" in await _next(bob)
    assert set(live._subscribers["c1"]) == {"bob"}
    await bob.aclose()


async def test_membership_is_checked_on_time_whatever_the_traffic(monkeypatch) -> None:
    monkeypatch.setattr(live, "MEMBER_CHECK_SECONDS", 0.05)
    member = {"alice": True}

    async def still(cid, principal):
        return member[principal]

    monkeypatch.setattr(live, "_still_member", still)
    gen = live.stream("c1", "alice")
    first = asyncio.ensure_future(_next(gen))
    await asyncio.sleep(0)
    live.broadcast("c1", "message", {"id": "m1"})
    await first
    member["alice"] = False  # removed by some other path
    await asyncio.sleep(0.06)
    live.broadcast("c1", "message", {"id": "m2"})  # busy channel: no ping ever
    with pytest.raises(StopAsyncIteration):
        await _next(gen)


async def test_a_subscriber_that_falls_behind_is_dropped(monkeypatch) -> None:
    monkeypatch.setattr(live, "MAX_QUEUED", 3)
    gen = live.stream("c1", "alice")
    first = asyncio.ensure_future(_next(gen))
    await asyncio.sleep(0)
    live.broadcast("c1", "message", {"id": "m0"})
    await first
    for i in range(1, 5):
        live.broadcast("c1", "message", {"id": f"m{i}"})
    assert live._subscribers == {}
    with pytest.raises(StopAsyncIteration):
        await _next(gen)


async def test_a_late_subscriber_gets_the_running_turn_first() -> None:
    log = live.live_log("c1")
    log.append(("text", {"mention_id": "n", "delta": "hi"}))
    gen = live.stream("c1", "bob")
    assert b"event: text" in await _next(gen)
    live.end_live_log("c1", log)
    assert "c1" not in live._live
    await gen.aclose()


async def test_closing_a_channel_ends_every_stream() -> None:
    gen = live.stream("c1", "alice")
    pending = asyncio.ensure_future(_next(gen))
    await asyncio.sleep(0)
    live.close_channel("c1")
    with pytest.raises(StopAsyncIteration):
        await pending


async def test_membership_is_checked_before_anything_is_sent(monkeypatch) -> None:
    async def gone(cid, principal):
        return False

    monkeypatch.setattr(live, "_still_member", gone)
    log = live.live_log("c1")
    log.append(("text", {"mention_id": "n", "delta": "secret"}))
    gen = live.stream("c1", "mallory")
    with pytest.raises(StopAsyncIteration):
        await _next(gen)  # not even the replay
    assert live._subscribers == {}
