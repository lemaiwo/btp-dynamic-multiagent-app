"""The live side of team channels: who listens to which channel and the SSE
body of one member (design 2026-12-20, ``docs/designs`` local).

Subscribers are kept per channel AND per person, so a removed member's (or
one who left) streams are closed at once (:func:`close_member`), and a
deleted channel's all of them (:func:`close_channel`). Each stream also
re-checks the membership every :data:`MEMBER_CHECK_SECONDS`, whatever the
traffic, before it sends anything more (a removal by any other path).

A subscriber's queue is bounded (:data:`MAX_QUEUED`); one that falls that far
behind is dropped (its stream ends; the client reconnects and catches up with
``GET .../messages?after=``). The subscription is made inside the response
body, so a client gone before the first send leaves nothing behind. Per
process (one app instance, like the runner).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from agents.db import SessionLocal
from agents.webchat import channels_store as cs
from agents.webchat import run

logger = logging.getLogger(__name__)

PING_SECONDS = 15.0
MEMBER_CHECK_SECONDS = 15.0
MAX_QUEUED = 1000
# A stream ends after this long (the client reconnects, is authenticated
# again and catches up); a person holds at most this many per channel (a new
# one closes their oldest).
MAX_STREAM_SECONDS = 1800.0
MAX_STREAMS_PER_PERSON = 5
REPLAYED = MAX_QUEUED // 2
_END = object()
_opened = itertools.count()


@dataclass(eq=False)
class Subscriber:
    principal: str
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=MAX_QUEUED))
    closed: bool = False
    opened: float = field(default_factory=time.monotonic)
    # The order of opening, for "close the oldest": ``time.monotonic`` ticks
    # every 15.6 ms on Windows before Python 3.13, so streams opened together
    # would tie and an arbitrary one would be closed.
    seq: int = field(default_factory=lambda: next(_opened))

    def close(self) -> None:
        """End the stream: it sends nothing more, at once."""
        self.closed = True
        try:
            self.queue.put_nowait(_END)  # wakes a stream waiting for the next event
        except asyncio.QueueFull:
            pass  # a full queue wakes it anyway


# channel id -> principal -> that person's open streams.
_subscribers: dict[str, dict[str, set[Subscriber]]] = {}
# channel id -> the newest :data:`REPLAYED` events of the running turn (a late
# subscriber gets them). Consecutive ``text`` deltas of one mention are kept
# as one event (:func:`log_event`), so the log holds the whole answer so far
# and only a turn of more than :data:`REPLAYED` other events loses its oldest.
_live: dict[str, deque[tuple[str, dict[str, Any]]]] = {}


def _all(cid: str) -> list[Subscriber]:
    return [s for subs in _subscribers.get(cid, {}).values() for s in subs]


def _remove(cid: str, sub: Subscriber) -> None:
    people = _subscribers.get(cid)
    if people is None:
        return
    subs = people.get(sub.principal)
    if subs is not None:
        subs.discard(sub)
        if not subs:
            people.pop(sub.principal, None)
    if not people:
        _subscribers.pop(cid, None)


def broadcast(cid: str, event: str, data: dict[str, Any]) -> None:
    """Send one event to every open stream of the channel; a subscriber whose
    queue is full is dropped."""
    for sub in _all(cid):
        if sub.closed:
            continue
        try:
            sub.queue.put_nowait((event, data))
        except asyncio.QueueFull:
            logger.info("channel stream: a subscriber fell behind and was dropped")
            sub.close()
            _remove(cid, sub)


def subscribe(cid: str, principal: str) -> Subscriber:
    """A new subscriber, given (the newest part of) the running turn's
    events so far first."""
    sub = Subscriber(principal)
    for item in list(_live.get(cid, ())):
        sub.queue.put_nowait(item)
    mine = _subscribers.setdefault(cid, {}).setdefault(principal, set())
    while len(mine) >= MAX_STREAMS_PER_PERSON:
        oldest = min(mine, key=lambda s: s.seq)
        oldest.close()
        mine.discard(oldest)
    mine.add(sub)
    return sub


def unsubscribe(cid: str, sub: Subscriber) -> None:
    sub.closed = True
    _remove(cid, sub)


def close_member(cid: str, principal: str) -> None:
    """Close every stream of ``principal`` in the channel (removed, or left)."""
    for sub in list(_subscribers.get(cid, {}).get(principal, ())):
        sub.close()
        _remove(cid, sub)


def close_channel(cid: str) -> None:
    for sub in _all(cid):
        sub.close()
    _subscribers.pop(cid, None)
    _live.pop(cid, None)


def live_log(cid: str) -> deque[tuple[str, dict[str, Any]]]:
    """Start the running turn's event log of the channel (bounded)."""
    log: deque[tuple[str, dict[str, Any]]] = deque(maxlen=REPLAYED)
    _live[cid] = log
    return log


def log_event(log: deque[tuple[str, dict[str, Any]]], event: str,
              data: dict[str, Any]) -> None:
    """Add one event of the running turn to its log. A ``text`` delta that
    follows a ``text`` delta of the same mention is merged into it (a new
    dict: the one that was broadcast is never changed), so a replay gives
    the whole text so far in few events instead of only its newest deltas."""
    if event == "text" and log:
        last_event, last = log[-1]
        if last_event == "text" and last.get("mention_id") == data.get("mention_id"):
            log[-1] = ("text", {**last, "delta": str(last.get("delta") or "")
                                + str(data.get("delta") or "")})
            return
    log.append((event, data))


def end_live_log(cid: str, log: deque[tuple[str, dict[str, Any]]]) -> None:
    if _live.get(cid) is log:
        _live.pop(cid, None)


async def _still_member(cid: str, principal: str) -> bool:
    try:
        async with SessionLocal() as db:
            return await cs.membership(db, cid, principal) is not None
    except Exception as exc:  # noqa: BLE001 - a read failure keeps the stream
        logger.warning("channel stream: membership check failed (%s)", type(exc).__name__)
        return True


async def stream(cid: str, principal: str) -> AsyncIterator[bytes]:
    """The SSE body of one member: the channel's events and ``: ping`` every
    :data:`PING_SECONDS`; it ends when the member is no longer one, and
    after :data:`MAX_STREAM_SECONDS` in any case (the client reconnects, so
    its token is validated again). Binds nothing across its ``yield``."""
    sub = subscribe(cid, principal)
    try:
        # Removed between the route's check and the subscription: nothing,
        # not even the replay.
        if not await _still_member(cid, principal):
            return
        checked = time.monotonic()
        ends = sub.opened + MAX_STREAM_SECONDS
        while not sub.closed:
            left = ends - time.monotonic()
            if left <= 0:
                return
            try:
                item = await asyncio.wait_for(sub.queue.get(), min(PING_SECONDS, left))
            except TimeoutError:
                item = None
            if sub.closed or item is _END:
                return
            if time.monotonic() - checked >= MEMBER_CHECK_SECONDS:
                if not await _still_member(cid, principal):
                    return
                checked = time.monotonic()
            if item is None:
                yield b": ping\n\n"
            else:
                event, data = item
                yield run.frame(event, data)
    finally:
        unsubscribe(cid, sub)
