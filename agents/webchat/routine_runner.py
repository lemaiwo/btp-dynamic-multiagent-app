"""Running web chat routines: the scheduler loop and one routine's run.

The design is ``docs/designs/2026-12-19-chat-routines.md`` (local). The
storage is ``agents/webchat/routine_store.py``, the routes
``agents/webchat/routine_routes.py`` (``POST /{id}/run`` calls :func:`spawn`).

**Identity.** A routine runs unattended, so it runs as its owner and nothing
more: ``current_principal`` = the owner, NO bearer token (``current_jwt``
unset), no claims (``current_claims`` unset) and access tier ``basic``,
whatever roles the owner holds. Every run, scheduled or "Run now", is a task
started in an EMPTY context (:func:`spawn`): ``create_task`` would copy the
caller's context, and "Run now" arrives in the owner's request, whose token
and claims the run must not carry. The task binds the principal (and the
app's public base URL, which a per-user ``oauth2`` server needs to find its
client) itself, in its own task. Tools that need the user's token refuse as
for any run without one; the turn is not interactive
(``TurnInput.interactive``), so a tool that would need a sign-in click fails
fast instead of waiting.

**A run** creates a new conversation of the owner (title
``<name> · <YYYY-MM-DD HH:MM> UTC``, access ``basic``, the routine's
``agent_ref``), takes its run lock and runs ONE ordinary web chat turn with
the prompt as the user message, through the turn code of ``POST
.../messages`` (``run.prepare_turn`` + ``run.start_turn``): document tools,
parts, usage, the cost ledger and retention are those of any conversation.
Nobody listens to the stream; the turn is stored all the same. One deadline,
:data:`TURN_SECONDS`, bounds the turn: then it is cancelled (stored as a
cancelled chat turn is) and the routine fails with ``timeout``. The outcome
goes to ``routine_store.finish_run``: a stored turn ``done`` is
``completed``; ``failed`` carries the turn's fixed error code
(``agent_unavailable``, ``credential_required``...) or ``run_failed``; a turn
cancelled at shutdown (or by its owner) is ``canceled`` and does not count as
a failure.

**The loop** (:func:`start` / :func:`stop`, from the app's lifespan; only
when ``CHAT_ROUTINES`` is not ``0``): every :data:`POLL_SECONDS` it lists the
due routines and claims each with ``routine_store.claim_due`` (one
conditional UPDATE: two app instances cannot both run one). A claimed routine
runs in its own task, at most :data:`MAX_CONCURRENT` at a time per process. A
routine that was due while the app was down runs once: the claim moves
``next_run_at`` to the next slot after now. An iteration never raises (logged
by exception class); one failing routine never stops the loop. At start the
rows a dead process left ``running`` become ``failed`` / ``interrupted``.

Exception text never reaches a log line or a row here: logs name the
exception class, ``last_error`` is a fixed code.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agents.access import BASIC, current_access
from agents.auth import current_base_url, current_principal, public_base_url
from agents.db import SessionLocal
from agents.webchat import routine_store as rs
from agents.webchat import run, store
from agents.webchat.routines import next_occurrence, routines_enabled

logger = logging.getLogger(__name__)

# Seconds between two looks for due routines; a module constant tests shrink.
POLL_SECONDS = 60.0
# The deadline of one routine turn.
TURN_SECONDS = 600.0
# Routine runs at a time per app instance.
MAX_CONCURRENT = 2
# Due routines claimed per iteration.
DUE_BATCH = 20

TIMEOUT = "timeout"

# The tasks of routine runs in flight (per process), and the loop's task.
_tasks: set[asyncio.Task] = set()
_loop_task: asyncio.Task | None = None
# One gate per event loop (tests run one loop per test).
_gate: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _semaphore() -> asyncio.Semaphore:
    global _gate
    loop = asyncio.get_running_loop()
    if _gate is None or _gate[0] is not loop:
        _gate = (loop, asyncio.Semaphore(MAX_CONCURRENT))
    return _gate[1]


def conversation_title(name: str, at: datetime) -> str:
    """``<routine name> · <YYYY-MM-DD HH:MM> UTC``."""
    return f"{name} · {at.strftime('%Y-%m-%d %H:%M')} UTC"


@dataclass
class _Outcome:
    status: str = rs.FAILED
    error: str | None = rs.FALLBACK_ERROR
    conversation_id: str | None = None


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------
def spawn(routine_id: str) -> asyncio.Task:
    """Start the run of a routine that was claimed (``claim_due`` or
    ``claim_now``) in an EMPTY context, so no token, claim or principal of
    the caller reaches it, and keep the task referenced."""
    task = asyncio.get_running_loop().create_task(
        _routine_task(routine_id), context=contextvars.Context()
    )
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def _routine_task(routine_id: str) -> None:
    outcome = _Outcome()
    try:
        async with _semaphore():
            await _execute(routine_id, outcome)
    except asyncio.CancelledError:
        if outcome.status == rs.FAILED and outcome.error == rs.FALLBACK_ERROR:
            outcome.status, outcome.error = rs.CANCELED, None
        await _record(routine_id, outcome)
        raise
    except Exception as exc:  # noqa: BLE001 - recorded as a failed run
        logger.warning("webchat routine %s: the run failed (%s)", routine_id,
                       type(exc).__name__)
        outcome.status, outcome.error = rs.FAILED, rs.FALLBACK_ERROR
    await _record(routine_id, outcome)


async def _execute(routine_id: str, outcome: _Outcome) -> None:
    """Create the conversation and run the turn as the routine's owner."""
    async with SessionLocal() as db:
        row = await rs.get_for_run(db, routine_id)
        if row is None:
            outcome.status, outcome.error = rs.FAILED, rs.FALLBACK_ERROR
            return
        principal, name, prompt, agent_ref = row.principal, row.name, row.prompt, row.agent_ref
    # Bound here, in the run's own (empty) context, and reset in it. No
    # current_jwt, no current_claims: they stay unset.
    principal_token = current_principal.set(principal)
    access_token = current_access.set(BASIC)
    base_token = current_base_url.set(public_base_url())
    try:
        await _run_turn(principal, name, prompt, agent_ref, outcome)
    finally:
        current_base_url.reset(base_token)
        current_access.reset(access_token)
        current_principal.reset(principal_token)


async def _run_turn(principal: str, name: str, prompt: str, agent_ref: str | None,
                    outcome: _Outcome) -> None:
    async with SessionLocal() as db:
        conv = await store.create_conversation(
            db, principal, title=conversation_title(name, rs.utcnow()), model=None,
            agent_ref=agent_ref, access=BASIC)
    outcome.conversation_id = conv.id
    async with SessionLocal() as db:
        if not await store.claim_run(db, conv.id, principal):
            raise RuntimeError("the new conversation could not be locked")
    started = False
    try:
        async with SessionLocal() as db:
            data, start_event = await run.prepare_turn(
                db, conv, principal=principal, text=prompt, uploads=[], model_name=None,
                access=BASIC, title=None, interactive=False)
        turn, queue = run.start_turn(data, start_event)
        started = True
    finally:
        if not started:
            async with SessionLocal() as db:
                await store.release_run(db, conv.id)
    # Nobody streams it: the turn keeps its own event log, which is read below.
    turn.unsubscribe(queue)
    task = turn.task
    if task is None:  # start_turn always sets it
        raise RuntimeError("the turn has no task")
    try:
        done, _ = await asyncio.wait({task}, timeout=TURN_SECONDS)
    except asyncio.CancelledError:
        # Shutdown: the turn stores itself as cancelled before this ends.
        task.cancel()
        await asyncio.wait({task})
        raise
    timed_out = not done
    if timed_out:
        task.cancel()
        await asyncio.wait({task})
    outcome.status, outcome.error = _outcome_of(turn, timed_out)


def _outcome_of(turn: run.Turn, timed_out: bool) -> tuple[str, str | None]:
    """The routine's status and error code from the turn's own events."""
    status: str | None = None
    code: str | None = None
    for event, data in turn.events:
        if event == "done":
            status = data.get("status")
        elif event == "error" and isinstance(data.get("code"), str):
            code = data["code"]
    if status == "done":
        return rs.COMPLETED, None
    if timed_out:
        return rs.FAILED, TIMEOUT
    if status == "canceled":
        return rs.CANCELED, None
    return rs.FAILED, code or rs.FALLBACK_ERROR


async def _write(routine_id: str, outcome: _Outcome) -> None:
    try:
        async with SessionLocal() as db:
            await rs.finish_run(db, routine_id, status=outcome.status, error=outcome.error,
                                conversation_id=outcome.conversation_id)
    except Exception as exc:  # noqa: BLE001 - the startup sweep closes the row
        logger.warning("webchat routine %s: storing the outcome failed (%s)", routine_id,
                       type(exc).__name__)


async def _record(routine_id: str, outcome: _Outcome) -> None:
    """Store the outcome; a cancel that lands meanwhile waits for it."""
    task = asyncio.ensure_future(_write(routine_id, outcome))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------
async def tick(now: datetime | None = None) -> list[asyncio.Task]:
    """One iteration: claim the due routines and start a run for each.
    Never raises; answers the runs it started."""
    started: list[asyncio.Task] = []
    try:
        now = now or rs.utcnow()
        async with SessionLocal() as db:
            due = [(row.id, row.next_run_at, row.kind, row.weekday, row.minute_of_day)
                   for row in await rs.list_due(db, now, limit=DUE_BATCH)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("webchat routines: listing due routines failed (%s)",
                       type(exc).__name__)
        return started
    for rid, seen, kind, weekday, minute in due:
        try:
            following = next_occurrence(kind, weekday, minute, now)
            async with SessionLocal() as db:
                claimed = await rs.claim_due(db, rid, seen, following, now)
            if claimed:
                started.append(spawn(rid))
        except Exception as exc:  # noqa: BLE001 - one routine never stops the others
            logger.warning("webchat routine %s: claiming failed (%s)", rid,
                           type(exc).__name__)
    return started


async def _loop() -> None:
    # The first look is one period after the start: a start is busy enough,
    # and a routine that was due while the app was down still runs once.
    while True:
        await asyncio.sleep(POLL_SECONDS)
        await tick()


def _ours(task: asyncio.Task | None) -> bool:
    """A task still running on this event loop. A lifespan that was torn
    down without its shutdown (a test cancelling it) leaves a task behind on
    a loop that is gone; it must neither block a new start nor be awaited."""
    return (task is not None and not task.done()
            and task.get_loop() is asyncio.get_running_loop())


async def start() -> bool:
    """Sweep the rows a dead process left running, then start the loop.
    Nothing at all when routines are switched off (``CHAT_ROUTINES=0``)."""
    global _loop_task
    if not routines_enabled():
        return False
    if _ours(_loop_task):
        return True
    try:
        async with SessionLocal() as db:
            swept = await rs.sweep_running_at_startup(db)
        if swept:
            logger.info("Marked %d web chat routine run(s) as interrupted", swept)
    except Exception as exc:  # noqa: BLE001 - the loop still starts
        logger.warning("webchat routines: the startup sweep failed (%s)", type(exc).__name__)
    _loop_task = asyncio.get_running_loop().create_task(_loop(), context=contextvars.Context())
    return True


async def stop() -> None:
    """Shutdown: stop the loop, cancel the runs in flight and let each store
    its turn and its outcome (``canceled``)."""
    global _loop_task
    loop_task, _loop_task = _loop_task, None
    if _ours(loop_task):
        loop_task.cancel()
        with suppress(asyncio.CancelledError):
            await loop_task
    while True:
        tasks: list[Any] = [t for t in _tasks if _ours(t)]
        if not tasks:
            _tasks.clear()  # what is left belongs to an event loop that is gone
            return
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)
