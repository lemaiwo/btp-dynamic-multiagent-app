"""Persistence of saved web chat dashboards (``chat_dashboards``,
``chat_dashboard_snapshots``; ``agents/webchat/dashboard_models.py``).

Two kinds of function:

* the owner's (:func:`create`, :func:`list_for`, :func:`get_owned`,
  :func:`newest_snapshot`, :func:`patch`, :func:`delete`,
  :func:`claim_refresh`): every read and write takes the principal, and a row
  of another principal is simply not found (``None`` / ``False``);
* the refresh run's and the app's (:func:`finish_ok`, :func:`finish_failed`,
  :func:`sweep_running_at_startup`, :func:`purge_snapshots_older_than`):
  system code by dashboard id, called only after an owner-scoped claim, at
  startup or by the retention pass; the routes never call them.

No FastAPI here. Statements run on SQLite, Postgres and SAP HANA alike: no
``RETURNING``; the ``Text`` columns (``refresh_prompt``, ``contract_json``,
``layout_json``, ``data_json``) are never compared, ordered or grouped; every
state change of the refresh lock is ONE conditional UPDATE judged by its
rowcount; ``IN`` lists go in chunks of 500.

Why the store deletes snapshots itself: the foreign key cascades on Postgres
and HANA, but SQLite does not enforce keys in this app.

The limit of :data:`MAX_DASHBOARDS` per principal is checked in the
transaction that inserts, as the routines' and the memory notes' are: on
SQLite under the write lock taken up front (``begin_exclusive_write``), on
Postgres and HANA after the principal's rows are locked ``FOR UPDATE``. Their
gap is this one's too: a principal with no dashboard yet has no row to lock,
so first creates at the same moment are not serialised there.

The field checks here are the last gate before the columns (lengths in UTF-16
units, as HANA's NVARCHAR counts), not the route's rules: a refusal is
:class:`DashboardRefused` with the field and a fixed text that never repeats
the value.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy import delete as sql_delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agents.db import SessionLocal, begin_exclusive_write, has_row_locks, stamp_moved
from agents.text_units import utf16_units
from agents.webchat.dashboard_models import ChatDashboard, ChatDashboardSnapshot

MAX_DASHBOARDS = 50
MAX_SNAPSHOTS = 10
MAX_SNAPSHOT_BYTES = 1024 * 1024
STALE_LOCK_SECONDS = 360
TITLE_MAX = 120
DESCRIPTION_MAX = 300
AGENT_REF_MAX = 80
REFRESH_PROMPT_MAX = 4000
STALE_MIN, STALE_MAX = 5, 10_080
_IN_CHUNK = 500

IDLE, RUNNING = "idle", "running"
OK, FAILED = "ok", "failed"
INTERRUPTED = "interrupted"
FALLBACK_ERROR = "run_failed"
ERROR_CODES = frozenset({
    "sign_in_needed", "agent_unavailable", "invalid_data", "no_result", "timeout",
    "model_unavailable", "run_failed", "interrupted", "canceled"})
ACCESS_VALUES = ("basic", "advanced")
REFRESH_MODES = ("manual", "on_open")

LIMIT_TEXT = f"You can have at most {MAX_DASHBOARDS} dashboards"
_TEXTS = {
    "title": "title: must be 1 to 120 characters on one line",
    "description": "description: must be at most 300 characters on one line",
    "agent_ref": "agent_ref: must be 1 to 80 characters",
    "access": "access: must be basic or advanced",
    "refresh_prompt": "refresh_prompt: must be 1 to 4,000 characters",
    "refresh_mode": "refresh_mode: must be manual or on_open",
    "stale_after_minutes": "stale_after_minutes: must be a whole number from 5 to 10,080",
    "source_conversation_id": "source_conversation_id: must be a conversation id",
    "contract": "contract: must be a JSON object",
    "layout": "layout: must be a JSON object",
    "first_data": "first_data: must be a plain JSON object of at most 1 MiB",
    "data": "data: must be JSON text of at most 1 MiB",
    "run_id": "run_id: must be 1 to 36 characters",
    "changes": "changes: unknown key",
}
# What PATCH may change; every other column is the store's or the refresh's.
PATCHABLE = frozenset({"title", "description", "agent_ref", "access", "refresh_prompt",
                       "refresh_mode", "stale_after_minutes", "layout"})
_COLUMN = {"contract": "contract_json", "layout": "layout_json"}
_ID_RE = re.compile(r"[0-9a-f-]{1,36}")
_NOT_ONE_LINE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class DashboardRefused(ValueError):
    """A write the store refuses. ``field`` names the field (``limit`` for
    :data:`MAX_DASHBOARDS`); ``detail`` is a fixed text, never the value."""

    def __init__(self, field: str, detail: str) -> None:
        super().__init__(detail)
        self.field = field
        self.detail = detail


def _refuse(field: str) -> DashboardRefused:
    return DashboardRefused(field, _TEXTS[field])


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime | None) -> datetime:
    """``value`` (now when None) as aware UTC, so a bound timestamp means the
    same instant on every database (SQLite stores the fields, not the zone)."""
    if value is None:
        return utcnow()
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _id_ok(value: Any) -> bool:
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


# ---------------------------------------------------------------------------
# The last gate before the columns
# ---------------------------------------------------------------------------
def _one_line(value: Any, field: str, limit: int, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if (not isinstance(value, str) or not value.strip() or utf16_units(value) > limit
            or any(unicodedata.category(ch) in _NOT_ONE_LINE for ch in value)):
        raise _refuse(field)
    return value


def _json_object(value: Any, field: str) -> str:
    """A dict as compact JSON, or JSON text kept as it is once it reads as an
    object (the layout's own serialiser wrote it)."""
    try:
        if isinstance(value, str):
            if isinstance(json.loads(value), dict):
                return value
        elif isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                              allow_nan=False)
    except ValueError:
        pass
    raise _refuse(field)


def _check(field: str, value: Any) -> Any:
    if field == "title":
        return _one_line(value, field, TITLE_MAX, required=True)
    if field == "description":
        return _one_line(value, field, DESCRIPTION_MAX, required=False)
    if field == "agent_ref":
        if not isinstance(value, str) or not value or utf16_units(value) > AGENT_REF_MAX:
            raise _refuse(field)
        return value
    if field == "access":
        if value not in ACCESS_VALUES:
            raise _refuse(field)
        return value
    if field == "refresh_mode":
        if value not in REFRESH_MODES:
            raise _refuse(field)
        return value
    if field == "refresh_prompt":
        if not isinstance(value, str) or not value.strip() or len(value) > REFRESH_PROMPT_MAX:
            raise _refuse(field)
        return value
    if field == "stale_after_minutes":
        if (not isinstance(value, int) or isinstance(value, bool)
                or not STALE_MIN <= value <= STALE_MAX):
            raise _refuse(field)
        return value
    if field == "source_conversation_id":
        if value is not None and not _id_ok(value):
            raise _refuse(field)
        return value
    if field in ("contract", "layout"):
        return _json_object(value, field)
    raise _refuse("changes")


def _snapshot_text(data: Any) -> str:
    try:
        if not isinstance(data, dict):
            raise ValueError
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ValueError:
        raise _refuse("first_data") from None
    if len(text.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        raise _refuse("first_data")
    return text


# ---------------------------------------------------------------------------
# The owner's functions
# ---------------------------------------------------------------------------
async def create(db: AsyncSession, principal: str, *, title: Any, description: Any,
                 agent_ref: Any, access: Any, refresh_prompt: Any, contract: Any,
                 layout: Any, refresh_mode: Any, stale_after_minutes: Any,
                 source_conversation_id: Any, first_data: Any) -> ChatDashboard:
    """Insert a dashboard of ``principal`` and, with ``first_data`` (the data
    the chat dashboard carried), its first snapshot in the same transaction.
    :class:`DashboardRefused` for a value the columns cannot hold and, field
    ``limit``, at :data:`MAX_DASHBOARDS`; nothing is written then."""
    given = {"title": title, "description": description, "agent_ref": agent_ref,
             "access": access, "refresh_prompt": refresh_prompt, "contract": contract,
             "layout": layout, "refresh_mode": refresh_mode,
             "stale_after_minutes": stale_after_minutes,
             "source_conversation_id": source_conversation_id}
    columns = {_COLUMN.get(k, k): _check(k, v) for k, v in given.items()}
    data_text = None if first_data is None else _snapshot_text(first_data)
    now = utcnow()
    await begin_exclusive_write(db)
    try:
        if has_row_locks(db):
            await db.execute(select(ChatDashboard.id)
                             .where(ChatDashboard.principal == principal).with_for_update())
        count = (await db.execute(
            select(func.count()).select_from(ChatDashboard)
            .where(ChatDashboard.principal == principal))).scalar_one()
        if count >= MAX_DASHBOARDS:
            raise DashboardRefused("limit", LIMIT_TEXT)
        row = ChatDashboard(principal=principal, created_at=now, updated_at=now, **columns)
        db.add(row)
        await db.flush()
        if data_text is not None:
            db.add(ChatDashboardSnapshot(id=str(uuid.uuid4()), dashboard_id=row.id,
                                         created_at=now, data_json=data_text))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    await db.refresh(row)
    return row


async def list_for(db: AsyncSession, principal: str) -> list[ChatDashboard]:
    """The principal's dashboards, newest ``updated_at`` first."""
    return list((await db.execute(
        select(ChatDashboard).where(ChatDashboard.principal == principal)
        .order_by(ChatDashboard.updated_at.desc(), ChatDashboard.id)
    )).scalars().all())


async def get_owned(db: AsyncSession, principal: str, dashboard_id: Any) -> ChatDashboard | None:
    """The dashboard when it is the principal's; ``None`` for another
    principal's, an unknown one or an id that is not of the id form."""
    if not _id_ok(dashboard_id):
        return None
    return (await db.execute(
        select(ChatDashboard).where(ChatDashboard.id == dashboard_id,
                                    ChatDashboard.principal == principal)
    )).scalar_one_or_none()


async def newest_snapshot(db: AsyncSession, principal: str,
                          dashboard_id: Any) -> ChatDashboardSnapshot | None:
    """The newest snapshot of the principal's dashboard (``None`` when there
    is none or the dashboard is not theirs)."""
    if not _id_ok(dashboard_id):
        return None
    return (await db.execute(
        select(ChatDashboardSnapshot)
        .join(ChatDashboard, ChatDashboard.id == ChatDashboardSnapshot.dashboard_id)
        .where(ChatDashboardSnapshot.dashboard_id == dashboard_id,
               ChatDashboard.principal == principal)
        .order_by(ChatDashboardSnapshot.created_at.desc(), ChatDashboardSnapshot.id.desc())
        .limit(1)
    )).scalar_one_or_none()


async def patch(db: AsyncSession, principal: str, dashboard_id: Any,
                expected_updated_at: datetime | None,
                changes: dict[str, Any]) -> ChatDashboard | Literal["stale"] | None:
    """Apply ``changes`` (keys of :data:`PATCHABLE`; ``layout`` a dict or the
    layout's JSON text) to the principal's dashboard, bump ``revision`` and
    ``updated_at``. ``None`` when it is not theirs; ``"stale"`` when its
    ``updated_at`` is no longer ``expected_updated_at`` (compared as instants
    under the row lock; a missing stamp is stale) and nothing is written.
    :class:`DashboardRefused` for an unknown key or a bad value, before the
    database is touched."""
    if not isinstance(changes, dict):
        raise _refuse("changes")
    columns = {_COLUMN.get(k, k): _check(k, v) if k in PATCHABLE else _check("", v)
               for k, v in changes.items()}
    if not _id_ok(dashboard_id):
        return None
    await begin_exclusive_write(db)
    try:
        row = (await db.execute(
            select(ChatDashboard).where(ChatDashboard.id == dashboard_id,
                                        ChatDashboard.principal == principal)
            .with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if row is None:
            await db.rollback()
            return None
        if expected_updated_at is None or stamp_moved(row.updated_at, expected_updated_at):
            await db.rollback()
            return "stale"
        for name, value in columns.items():
            setattr(row, name, value)
        row.revision = (row.revision or 0) + 1
        row.updated_at = utcnow()
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    await db.refresh(row)
    return row


async def delete(db: AsyncSession, principal: str, dashboard_id: Any) -> bool:
    """Delete the principal's dashboard with its snapshots (explicitly: SQLite
    does not cascade). False when it is not theirs. A refresh that finishes
    afterwards finds no row and writes nothing (:func:`finish_ok`)."""
    if not _id_ok(dashboard_id):
        return False
    await begin_exclusive_write(db)
    try:
        owned = (await db.execute(
            select(ChatDashboard.id).where(ChatDashboard.id == dashboard_id,
                                           ChatDashboard.principal == principal)
            .with_for_update())).first()
        if owned is None:
            await db.rollback()
            return False
        await db.execute(sql_delete(ChatDashboardSnapshot)
                         .where(ChatDashboardSnapshot.dashboard_id == dashboard_id)
                         .execution_options(synchronize_session=False))
        result = await db.execute(sql_delete(ChatDashboard)
                                  .where(ChatDashboard.id == dashboard_id,
                                         ChatDashboard.principal == principal)
                                  .execution_options(synchronize_session=False))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return (result.rowcount or 0) == 1


async def _write(db: AsyncSession, statement: Any) -> int:
    """Run one UPDATE / DELETE and commit; roll back when either raises.
    Answers the rowcount."""
    try:
        result = await db.execute(statement.execution_options(synchronize_session=False))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return result.rowcount or 0


async def claim_refresh(db: AsyncSession, principal: str, dashboard_id: Any, *,
                        now: datetime | None = None) -> datetime | None:
    """Take the refresh lock of the principal's dashboard: ONE conditional
    UPDATE that sets ``refresh_status`` ``running``, ``refresh_started_at`` and
    ``updated_at`` to the claim stamp ``now``. It reaches the row when the row
    is the principal's and either has no start stamp, or its lock is older
    than :data:`STALE_LOCK_SECONDS` (a run that died), or it is idle with a
    stamp before ``now``.

    Answers the claim stamp (aware UTC, as written) to the claimer whose
    UPDATE reached the row, else ``None``. It is the claim's identity, which
    :func:`finish_ok` / :func:`finish_failed` match, so a run whose lock was
    taken over cannot finish the newer run; strictly later than the stamp it
    replaces (a backward clock refuses until it passes it).

    The stamp is cut to whole milliseconds, a value SQLite, PostgreSQL
    (microseconds) and SAP HANA (seven fractional digits) all store exactly,
    and a finish matches it as the millisecond it names
    (:func:`claim_matches`), not by equality of a round-tripped timestamp:
    two claims of one dashboard are at least a millisecond apart (a claim in
    the same millisecond is refused by ``started < now``)."""
    if not _id_ok(dashboard_id):
        return None
    now = claim_stamp(now)
    started = ChatDashboard.refresh_started_at
    stale = now - timedelta(seconds=STALE_LOCK_SECONDS)
    count = await _write(db, update(ChatDashboard)
                         .where(ChatDashboard.id == dashboard_id,
                                ChatDashboard.principal == principal,
                                or_(started.is_(None), started < stale,
                                    and_(ChatDashboard.refresh_status == IDLE, started < now)))
                         .values(refresh_status=RUNNING, refresh_started_at=now, updated_at=now))
    return now if count == 1 else None


_CLAIM_STEP = timedelta(milliseconds=1)


def claim_stamp(now: datetime | None = None) -> datetime:
    """``now`` (aware UTC; the clock when None) cut to whole milliseconds:
    the form a claim stamp is written in."""
    now = _utc(now)
    return now.replace(microsecond=now.microsecond - now.microsecond % 1000)


def claim_matches(stored: datetime | None, claimed_at: datetime) -> bool:
    """``stored`` (a row's ``refresh_started_at`` as read back) is the claim
    ``claimed_at``: within the millisecond it names (in Python, as
    :func:`_claimed_by` in SQL)."""
    if stored is None:
        return False
    start = claim_stamp(claimed_at)
    return start <= _utc(stored) < start + _CLAIM_STEP


def _claimed_by(claimed_at: datetime) -> Any:
    """The WHERE terms of a finish: the row is still running the claim that
    wrote ``claimed_at``: its start stamp lies within the millisecond the
    claim names (a range, so a database that hands the stamp back with a
    different sub-millisecond form still matches; no later claim can fall in
    it)."""
    if not isinstance(claimed_at, datetime):
        raise TypeError("claimed_at: the stamp claim_refresh answered")
    start = claim_stamp(claimed_at)
    started = ChatDashboard.refresh_started_at
    return and_(ChatDashboard.refresh_status == RUNNING,
                started >= start, started < start + _CLAIM_STEP)


# ---------------------------------------------------------------------------
# The refresh run's and the app's functions (system code, by id)
# ---------------------------------------------------------------------------
async def finish_ok(db: AsyncSession, dashboard_id: str, run_id: str, data_json: str,
                    model: str | None, *, claimed_at: datetime,
                    now: datetime | None = None) -> bool:
    """Record a successful refresh in one transaction: the lock released with
    ``last_refresh_status`` ``ok`` (a conditional UPDATE WHERE the row still
    runs the claim ``claimed_at``, the stamp :func:`claim_refresh` answered),
    the snapshot ``run_id`` inserted and the other snapshots beyond the newest
    :data:`MAX_SNAPSHOTS` deleted (never ``run_id`` itself, whatever the clocks
    say). The UPDATE goes first so the row lock is held before the insert.
    False, and nothing written, when the row was deleted, swept or taken over
    by another claim meanwhile."""
    if not isinstance(data_json, str) or len(data_json.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        raise _refuse("data")
    if not isinstance(run_id, str) or not 0 < len(run_id) <= 36:
        raise _refuse("run_id")
    mine = _claimed_by(claimed_at)
    model = model[:128] if isinstance(model, str) and model else None
    now = _utc(now)
    try:
        result = await db.execute(
            update(ChatDashboard)
            .where(ChatDashboard.id == dashboard_id, mine)
            .values(refresh_status=IDLE, last_refresh_status=OK, last_refreshed_at=now,
                    last_refresh_error=None, updated_at=now)
            .execution_options(synchronize_session=False))
        if (result.rowcount or 0) != 1:
            await db.rollback()
            return False
        db.add(ChatDashboardSnapshot(id=run_id, dashboard_id=dashboard_id, created_at=now,
                                     data_json=data_json, model=model))
        await db.flush()
        others = [sid for sid in (await db.execute(
            select(ChatDashboardSnapshot.id)
            .where(ChatDashboardSnapshot.dashboard_id == dashboard_id)
            .order_by(ChatDashboardSnapshot.created_at.desc(), ChatDashboardSnapshot.id.desc())
        )).scalars().all() if sid != run_id]
        doomed = others[MAX_SNAPSHOTS - 1:]
        for start in range(0, len(doomed), _IN_CHUNK):
            await db.execute(sql_delete(ChatDashboardSnapshot)
                             .where(ChatDashboardSnapshot.id.in_(doomed[start:start + _IN_CHUNK]))
                             .execution_options(synchronize_session=False))
        await db.commit()
    except IntegrityError:
        # The dashboard went between the UPDATE and the insert (a key on
        # Postgres and HANA), or the run id is taken: nothing is written.
        await db.rollback()
        return False
    except BaseException:
        await db.rollback()
        raise
    return True


async def finish_failed(db: AsyncSession, dashboard_id: str, code: Any, *,
                        claimed_at: datetime, now: datetime | None = None) -> bool:
    """Record a failed refresh: the lock released with ``last_refresh_status``
    ``failed`` and ``last_refresh_error`` ``code`` (one of
    :data:`ERROR_CODES`, anything else :data:`FALLBACK_ERROR`), WHERE the row
    still runs the claim ``claimed_at``. The snapshots are left alone. False
    when the row was deleted, swept or taken over by another claim."""
    mine = _claimed_by(claimed_at)
    code = code if code in ERROR_CODES else FALLBACK_ERROR
    count = await _write(db, update(ChatDashboard)
                         .where(ChatDashboard.id == dashboard_id, mine)
                         .values(refresh_status=IDLE, last_refresh_status=FAILED,
                                 last_refresh_error=code, updated_at=_utc(now)))
    return count == 1


async def sweep_running_at_startup(db: AsyncSession | None = None) -> int:
    """At startup: every dashboard left ``running`` (its task died with the
    last process) becomes idle, ``failed``, ``interrupted``. Assumes ONE app
    instance, like the app's other startup sweeps. Answers how many rows it
    changed."""
    if db is None:
        async with SessionLocal() as session:
            return await sweep_running_at_startup(session)
    return await _write(db, update(ChatDashboard)
                        .where(ChatDashboard.refresh_status == RUNNING)
                        .values(refresh_status=IDLE, last_refresh_status=FAILED,
                                last_refresh_error=INTERRUPTED, updated_at=utcnow()))


async def purge_snapshots_older_than(db: AsyncSession, days: Any) -> int:
    """Delete the snapshots older than ``days`` (the chat retention; below 1,
    or not a whole number, nothing). The dashboards are kept. Answers how
    many went."""
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        return 0
    cutoff = utcnow() - timedelta(days=days)
    return await _write(db, sql_delete(ChatDashboardSnapshot)
                        .where(ChatDashboardSnapshot.created_at < cutoff))
