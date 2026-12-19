"""Persistence of web chat routines (``chat_routines``, ``agents.db.ChatRoutine``).

Two kinds of function:

* the owner's CRUD (:func:`list_routines`, :func:`get_routine`,
  :func:`create_routine`, :func:`update_routine`, :func:`delete_routine`,
  :func:`disable_for_agent`): every read and write takes the principal, and a
  row of another principal is simply not found (``None`` / ``False``);
* the scheduler's (:func:`list_due`, :func:`claim_due`, :func:`get_for_run`,
  :func:`finish_run`, :func:`sweep_running_at_startup`): system code that
  works across owners by routine id; the routes never call them;
* :func:`claim_now`, the owner's "Run now" claim (owner-scoped, like the CRUD).

No FastAPI here. Statements run on SQLite, Postgres and SAP HANA alike: no
``RETURNING``; ``prompt`` (``Text``) is never compared, ordered or grouped;
every state change the scheduler makes is a conditional UPDATE judged by its
rowcount. Refusals are ``ValueError`` with a fixed code
(:data:`NAME_TAKEN`, :data:`LIMIT_REACHED`) that the route maps to a status.

The limit of :data:`MAX_ROUTINES` per principal is checked in the transaction
that inserts: on SQLite under the write lock taken up front
(``begin_exclusive_write``), on Postgres and HANA after the principal's
existing rows are locked ``FOR UPDATE`` (a second create waits for the first
and then counts what it committed). The one gap: a principal with no routine
yet has no row to lock, so creates that all start from zero routines at the
same moment are not serialised (at most one user's own rows exceed the limit,
by the number of such simultaneous requests).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agents.db import ChatRoutine, begin_exclusive_write, has_row_locks
from agents.ide.models import iso_utc
from agents.webchat import routines as r
from agents.webchat.my_models import name_key

MAX_ROUTINES = r.MAX_ROUTINES
# After this many failed runs in a row a routine is switched off.
MAX_FAILURES = 5
# A row left ``running`` longer than this (one turn is bounded by 600 s) is
# due again: an instance that died mid-run must not stop the routine for good.
STALE_RUNNING = timedelta(seconds=900)

NAME_TAKEN = "name_taken"
LIMIT_REACHED = "limit_reached"

RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
CANCELED = "canceled"
DISABLED = "disabled"
FINISHED_STATUSES = (COMPLETED, FAILED, CANCELED)

INTERRUPTED = "interrupted"
AGENT_UNAVAILABLE = "agent_unavailable"
# What ``finish_run`` stores for an error that is not a code.
FALLBACK_ERROR = "run_failed"
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _instant(session: AsyncSession, value: datetime) -> datetime:
    """``value`` as this database hands its timestamps back, for an equality
    or ordering compare: aware UTC on Postgres, naive UTC on SQLite and HANA."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    if session.get_bind().dialect.name in ("sqlite", "hana"):
        return value.replace(tzinfo=None)
    return value


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------
def routine_out(row: ChatRoutine, agent_name: str | None = None) -> dict[str, Any]:
    """The routine as the API answers it. ``agent_name`` is the display name
    of ``agent_ref`` the caller resolved (``user_agents.display_names``)."""
    return {
        "id": row.id,
        "name": row.name,
        "agent_ref": row.agent_ref,
        "agent_name": agent_name,
        "prompt": row.prompt,
        "schedule": {"kind": row.kind, "time": r.time_text(row.minute_of_day),
                     "weekday": row.weekday},
        "enabled": bool(row.enabled),
        "next_run_at": iso_utc(row.next_run_at),
        "last_run_at": iso_utc(row.last_run_at),
        "last_status": row.last_status,
        "last_error": row.last_error,
        "last_conversation_id": row.last_conversation_id,
        "failures": row.failures or 0,
    }


# ---------------------------------------------------------------------------
# The owner's CRUD
# ---------------------------------------------------------------------------
async def list_routines(db: AsyncSession, principal: str) -> list[ChatRoutine]:
    return list((await db.execute(
        select(ChatRoutine).where(ChatRoutine.principal == principal)
        .order_by(ChatRoutine.name_key, ChatRoutine.id)
    )).scalars().all())


async def get_routine(db: AsyncSession, principal: str, rid: str) -> ChatRoutine | None:
    return (await db.execute(
        select(ChatRoutine).where(ChatRoutine.id == rid, ChatRoutine.principal == principal)
    )).scalar_one_or_none()


async def count_routines(db: AsyncSession, principal: str) -> int:
    return (await db.execute(
        select(func.count()).select_from(ChatRoutine)
        .where(ChatRoutine.principal == principal)
    )).scalar_one()


async def _name_taken(db: AsyncSession, principal: str, key: str,
                      except_id: str | None = None) -> bool:
    stmt = select(ChatRoutine.id).where(ChatRoutine.principal == principal,
                                        ChatRoutine.name_key == key)
    if except_id is not None:
        stmt = stmt.where(ChatRoutine.id != except_id)
    return (await db.execute(stmt.limit(1))).first() is not None


def _next_run(data: r.RoutineIn, now: datetime) -> datetime | None:
    if not data.enabled:
        return None
    s = data.schedule
    return r.next_occurrence(s.kind, s.weekday, s.minute_of_day, now)


async def create_routine(db: AsyncSession, principal: str, data: r.RoutineIn, *,
                         now: datetime | None = None) -> ChatRoutine:
    """Insert a routine of ``principal``; ``next_run_at`` from ``now``
    (``None`` while disabled). ``ValueError(LIMIT_REACHED)`` at
    :data:`MAX_ROUTINES`, ``ValueError(NAME_TAKEN)`` for a name the
    principal already uses (case-insensitive); nothing is written then."""
    now = now or utcnow()
    await begin_exclusive_write(db)
    try:
        if has_row_locks(db):
            await db.execute(select(ChatRoutine.id)
                             .where(ChatRoutine.principal == principal)
                             .with_for_update())
        if await count_routines(db, principal) >= MAX_ROUTINES:
            raise ValueError(LIMIT_REACHED)
        key = name_key(data.name)
        if await _name_taken(db, principal, key):
            raise ValueError(NAME_TAKEN)
        row = ChatRoutine(principal=principal, name=data.name, name_key=key,
                          agent_ref=data.agent_ref, prompt=data.prompt,
                          enabled=1 if data.enabled else 0,
                          next_run_at=_next_run(data, now), failures=0,
                          created_at=now, updated_at=now,
                          **r.schedule_columns(data.schedule))
        db.add(row)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError(NAME_TAKEN) from None
    except BaseException:
        await db.rollback()
        raise
    await db.refresh(row)
    return row


async def update_routine(db: AsyncSession, principal: str, rid: str, data: r.RoutineIn, *,
                         now: datetime | None = None) -> ChatRoutine | None:
    """Replace a routine of ``principal`` (``None`` when it is not theirs).

    ``next_run_at`` is computed again only when the schedule or ``enabled``
    changes (``None`` while disabled), so an edit of name or prompt does not
    move a run that is due. Switching it on again resets ``failures`` and
    ``last_error``, and a ``last_status`` of ``disabled`` (the switch-off)
    goes back to ``None``. ``ValueError(NAME_TAKEN)`` as for a create.
    """
    now = now or utcnow()
    row = await get_routine(db, principal, rid)
    if row is None:
        return None
    key = name_key(data.name)
    if await _name_taken(db, principal, key, except_id=rid):
        raise ValueError(NAME_TAKEN)
    columns = r.schedule_columns(data.schedule)
    was_enabled = bool(row.enabled)
    schedule_changed = any(getattr(row, k) != v for k, v in columns.items())
    row.name, row.name_key = data.name, key
    row.agent_ref, row.prompt = data.agent_ref, data.prompt
    for k, v in columns.items():
        setattr(row, k, v)
    row.enabled = 1 if data.enabled else 0
    if schedule_changed or was_enabled != data.enabled:
        row.next_run_at = _next_run(data, now)
    if data.enabled and not was_enabled:
        row.failures = 0
        row.last_error = None
        if row.last_status == DISABLED:
            row.last_status = None
    row.updated_at = now
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError(NAME_TAKEN) from None
    await db.refresh(row)
    return row


async def delete_routine(db: AsyncSession, principal: str, rid: str) -> bool:
    result = await db.execute(
        delete(ChatRoutine)
        .where(ChatRoutine.id == rid, ChatRoutine.principal == principal)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return (result.rowcount or 0) > 0


async def disable_for_agent(db: AsyncSession, principal: str, agent_ref: str, *,
                            commit: bool = True) -> int:
    """Switch off the routines of ``principal`` that point at ``agent_ref``
    (a personal agent being deleted): ``enabled`` 0, no next run,
    ``last_error`` ``agent_unavailable`` and ``last_status`` ``disabled``,
    except a row that is running now keeps ``running`` (its run writes the
    outcome). Answers how many rows it switched off. ``commit=False`` leaves
    the write in the caller's transaction (the agent's delete)."""
    result = await db.execute(
        update(ChatRoutine)
        .where(ChatRoutine.principal == principal, ChatRoutine.agent_ref == agent_ref,
               ChatRoutine.enabled == 1)
        .values(enabled=0, next_run_at=None, last_error=AGENT_UNAVAILABLE,
                last_status=case((ChatRoutine.last_status == RUNNING, RUNNING),
                                 else_=DISABLED),
                updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    if commit:
        await db.commit()
    return result.rowcount or 0


# ---------------------------------------------------------------------------
# The scheduler's functions (system code, across owners)
# ---------------------------------------------------------------------------
def _not_running(session: AsyncSession, now: datetime) -> Any:
    """Not running now, or running for longer than :data:`STALE_RUNNING`."""
    stale = _instant(session, now - STALE_RUNNING)
    return or_(ChatRoutine.last_status.is_(None), ChatRoutine.last_status != RUNNING,
               ChatRoutine.last_run_at.is_(None), ChatRoutine.last_run_at < stale)


async def list_due(session: AsyncSession, now: datetime, limit: int = 20) -> list[ChatRoutine]:
    """Up to ``limit`` enabled routines with ``next_run_at <= now`` that are
    not running, earliest first. Read only: :func:`claim_due` decides."""
    return list((await session.execute(
        select(ChatRoutine)
        .where(ChatRoutine.enabled == 1, ChatRoutine.next_run_at.is_not(None),
               ChatRoutine.next_run_at <= _instant(session, now),
               _not_running(session, now))
        .order_by(ChatRoutine.next_run_at, ChatRoutine.id)
        .limit(limit)
    )).scalars().all())


async def claim_due(session: AsyncSession, routine_id: str, seen_next_run_at: datetime,
                    next_run_at: datetime, now: datetime) -> bool:
    """Claim one due routine: ONE conditional UPDATE that moves
    ``next_run_at`` on, sets ``last_status`` ``running`` and ``last_run_at``,
    WHERE the row still has the ``next_run_at`` that was read (a timestamp
    compare), is enabled and is not running. True only for the claimer whose
    UPDATE reached the row, so two instances cannot both run it."""
    result = await session.execute(
        update(ChatRoutine)
        .where(ChatRoutine.id == routine_id,
               ChatRoutine.next_run_at == _instant(session, seen_next_run_at),
               ChatRoutine.enabled == 1,
               _not_running(session, now))
        .values(next_run_at=next_run_at, last_status=RUNNING, last_run_at=now,
                updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return (result.rowcount or 0) == 1


async def claim_now(session: AsyncSession, principal: str, routine_id: str,
                    now: datetime) -> bool:
    """Claim the owner's routine for "Run now": ONE conditional UPDATE that
    sets ``last_status`` ``running`` and ``last_run_at`` WHERE the row is the
    principal's and is not running (as :func:`claim_due` judges it). Whether
    it is switched on does not matter, and ``next_run_at`` is left alone: the
    schedule does not move. True only for the claimer whose UPDATE reached
    the row."""
    result = await session.execute(
        update(ChatRoutine)
        .where(ChatRoutine.id == routine_id, ChatRoutine.principal == principal,
               _not_running(session, now))
        .values(last_status=RUNNING, last_run_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return (result.rowcount or 0) == 1


async def stamp_running(session: AsyncSession, routine_id: str, now: datetime) -> bool:
    """Renew ``last_run_at`` of a routine that is ``running`` (its run left
    the queue, or still waits for a slot), so the stale rule of
    :func:`claim_due` / :func:`claim_now` never fires for a run that is
    alive. True when the row was running."""
    result = await session.execute(
        update(ChatRoutine)
        .where(ChatRoutine.id == routine_id, ChatRoutine.last_status == RUNNING)
        .values(last_run_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return (result.rowcount or 0) == 1


async def get_for_run(session: AsyncSession, routine_id: str) -> ChatRoutine | None:
    """The routine a claimed run reads (system code: by id, any owner)."""
    return await session.get(ChatRoutine, routine_id)


async def finish_run(session: AsyncSession, routine_id: str, *, status: str,
                     error: str | None = None,
                     conversation_id: str | None = None) -> bool:
    """Write the outcome of a run: ``status`` one of ``completed``,
    ``failed``, ``canceled``. ``completed`` resets ``failures`` to 0 and
    clears ``last_error``; ``failed`` adds one; ``canceled`` (shutdown)
    leaves the count. ``error`` is stored only in the form of a code
    (``[a-z][a-z0-9_]*``, at most 64), anything else as
    :data:`FALLBACK_ERROR`; a row that :func:`disable_for_agent` switched
    off meanwhile keeps ``agent_unavailable``, so it is never off without a
    reason. When ``failures`` reaches :data:`MAX_FAILURES`
    the routine is switched off (``enabled`` 0, no next run, ``last_status``
    ``disabled``). False when the routine no longer exists. ``next_run_at``
    is not touched: the claim moved it."""
    if status not in FINISHED_STATUSES:
        raise ValueError("status: must be completed, failed or canceled")
    code: str | None = None
    if status != COMPLETED and error is not None:
        code = error if _CODE_RE.fullmatch(error) else FALLBACK_ERROR
    # A row switched off for its agent while this run ran
    # (:func:`disable_for_agent`) keeps that reason, whatever the run did.
    switched_off = and_(ChatRoutine.enabled == 0,
                        ChatRoutine.last_error == AGENT_UNAVAILABLE)
    values: dict[str, Any] = {
        "last_status": status,
        "last_error": case((switched_off, AGENT_UNAVAILABLE), else_=code),
        "updated_at": utcnow(),
    }
    if conversation_id is not None:
        values["last_conversation_id"] = conversation_id
    if status == COMPLETED:
        values["failures"] = 0
    elif status == FAILED:
        values["failures"] = ChatRoutine.failures + 1
    result = await session.execute(
        update(ChatRoutine).where(ChatRoutine.id == routine_id).values(**values)
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) == 0:
        await session.commit()
        return False
    if status == FAILED:
        await session.execute(
            update(ChatRoutine)
            .where(ChatRoutine.id == routine_id, ChatRoutine.failures >= MAX_FAILURES,
                   ChatRoutine.enabled == 1)
            .values(enabled=0, next_run_at=None, last_status=DISABLED)
            .execution_options(synchronize_session=False)
        )
    await session.commit()
    return True


async def sweep_running_at_startup(session: AsyncSession) -> int:
    """At startup: every row left ``running`` (its task died with the last
    process) becomes ``failed`` with ``last_error`` ``interrupted``.
    ``failures`` is left as it is: a restart is not the routine's fault.
    Answers how many rows it changed."""
    result = await session.execute(
        update(ChatRoutine).where(ChatRoutine.last_status == RUNNING)
        .values(last_status=FAILED, last_error=INTERRUPTED,
                updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return result.rowcount or 0
