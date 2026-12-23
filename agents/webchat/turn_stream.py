"""The live side of a web chat turn: :class:`Turn` (its event log and who
is listening), the per-process table of turns in flight, and the SSE body a
subscriber reads (``agents/webchat/run.py`` runs the turn; split out of it,
no behaviour changed; ``run`` re-exports every name).

A subscriber gets the events so far, then the live ones; a client that goes
away only stops receiving. ``: ping`` every :data:`PING_SECONDS`.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from agents import model_usage

PING_SECONDS = 15.0

SSE_HEADERS = {
    # The approuter gzips text/* and so buffers a whole stream; it skips a
    # body marked no-transform. X-Accel-Buffering switches off nginx-style
    # buffering on the way (the same trick as agents/chat_app.py).
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}

_END = object()


@dataclass
class Turn:
    """The live state of one turn: its event log and who is listening."""

    conversation_id: str
    assistant_message_id: str
    principal: str
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    task: asyncio.Task | None = None
    finalized: bool = False
    closed: bool = False
    # Given up by whoever started it (``detach_turn``): its store leaves the
    # conversation's run lock alone.
    detached: bool = False
    started: float = field(default_factory=time.monotonic)
    # The turn's per-model token counts (agents/model_usage.py), bound in
    # ``_run`` and stored by ``_finalize`` on every outcome.
    usage_collector: model_usage.UsageCollector = field(
        default_factory=model_usage.UsageCollector)

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        if self.closed:
            return
        self.events.append((event, data))
        for queue in self.subscribers:
            queue.put_nowait((event, data))

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        for item in self.events:
            queue.put_nowait(item)
        if self.closed:
            queue.put_nowait(_END)
        else:
            self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.subscribers.discard(queue)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for queue in self.subscribers:
            queue.put_nowait(_END)
        self.subscribers.clear()

    @property
    def running(self) -> bool:
        return not self.closed


# conversation id -> its turn in flight. Per process.
_turns: dict[str, Turn] = {}
_tasks: set[asyncio.Task] = set()


def live_turn(conversation_id: str) -> Turn | None:
    turn = _turns.get(conversation_id)
    return turn if turn is not None and turn.running else None


def frame(event: str, data: dict[str, Any]) -> bytes:
    """One SSE frame. JSON never holds a raw line break, so one data line."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


async def sse(turn: Turn, queue: asyncio.Queue) -> AsyncIterator[bytes]:
    """The SSE body of one subscriber; ``: ping`` every ``PING_SECONDS``.

    Starlette stops this generator when the client goes away; the run task
    is not touched by that.
    """
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), PING_SECONDS)
            except TimeoutError:
                yield b": ping\n\n"
                continue
            if item is _END:
                return
            event, data = item
            yield frame(event, data)
    finally:
        turn.unsubscribe(queue)
