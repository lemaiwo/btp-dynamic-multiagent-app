"""Web chat routines: the schedule maths, the request model, the switch and
the storage of ``chat_routines`` (``agents/webchat/routines.py``,
``agents/webchat/routine_store.py``, ``agents.db.ChatRoutine``).

The scheduler loop and the run are a later task; this suite holds what they
build on: ``claim_due`` (one conditional UPDATE judged by its rowcount),
``list_due``, ``finish_run`` (the auto-disable after five failures), the
startup sweep and ``disable_for_agent``.

Run:  .venv/bin/python -m pytest tests/test_webchat_routines_storage.py -q
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from sqlalchemy import delete, select, update  # noqa: E402

from agents.db import ChatRoutine, SessionLocal, init_db  # noqa: E402
from agents.webchat import routine_store as rs  # noqa: E402
from agents.webchat import routines as r  # noqa: E402

UTC = timezone.utc
ALICE = "alice@example.com"
BOB = "bob@example.com"
SECRET = "S3cr3t-value-xyz"


def at(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=UTC)


def aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# next_occurrence
# ---------------------------------------------------------------------------
def test_daily_later_today() -> None:
    assert r.next_occurrence("daily", None, 9 * 60, at(2026, 12, 19, 8)) == at(2026, 12, 19, 9)


def test_daily_is_strictly_after() -> None:
    assert r.next_occurrence("daily", None, 8 * 60, at(2026, 12, 19, 8)) == at(2026, 12, 20, 8)
    assert r.next_occurrence("daily", None, 8 * 60, at(2026, 12, 19, 8, 0, 30)) \
        == at(2026, 12, 20, 8)


def test_daily_across_month_and_year() -> None:
    assert r.next_occurrence("daily", None, 0, at(2026, 12, 31, 23, 59)) == at(2027, 1, 1)


def test_weekly() -> None:
    saturday = at(2026, 12, 19, 10)  # weekday 5
    assert saturday.weekday() == 5
    assert r.next_occurrence("weekly", 5, 600, saturday) == at(2026, 12, 26, 10)
    assert r.next_occurrence("weekly", 5, 601, saturday) == at(2026, 12, 19, 10, 1)
    assert r.next_occurrence("weekly", 0, 0, saturday) == at(2026, 12, 21)
    assert r.next_occurrence("weekly", 4, 1439, saturday) == at(2026, 12, 25, 23, 59)


def test_result_is_aware_utc_and_naive_input_is_utc() -> None:
    got = r.next_occurrence("daily", None, 60, datetime(2026, 12, 19, 0, 30))
    assert got == at(2026, 12, 19, 1) and got.tzinfo is not None
    assert got.utcoffset() == timedelta(0)
    cet = timezone(timedelta(hours=1))
    # 00:30 CET is 23:30 UTC the day before.
    assert r.next_occurrence("daily", None, 23 * 60 + 45,
                             datetime(2026, 12, 20, 0, 30, tzinfo=cet)) == at(2026, 12, 19, 23, 45)


@pytest.mark.parametrize("kind,weekday,minute", [
    ("hourly", None, 0), ("daily", None, -1), ("daily", None, 1440),
    ("weekly", None, 0), ("weekly", 7, 0), ("weekly", -1, 0), ("daily", 3, 0),
])
def test_next_occurrence_refuses_bad_input(kind: str, weekday: int | None, minute: int) -> None:
    with pytest.raises(ValueError):
        r.next_occurrence(kind, weekday, minute, at(2026, 12, 19))


# ---------------------------------------------------------------------------
# The request model
# ---------------------------------------------------------------------------
def body(**over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": "Morning report", "agent_ref": None, "prompt": "Summarise the news.",
        "schedule": {"kind": "daily", "time": "07:30"}, "enabled": True,
    }
    out.update(over)
    return out


def test_model_daily_and_weekly() -> None:
    m = r.RoutineIn.model_validate(body())
    assert (m.schedule.kind, m.schedule.weekday, m.schedule.minute_of_day) == ("daily", None, 450)
    w = r.RoutineIn.model_validate(body(schedule={"kind": "weekly", "time": "23:59",
                                                   "weekday": 6}))
    assert (w.schedule.weekday, w.schedule.minute_of_day) == (6, 1439)
    assert r.RoutineIn.model_validate(
        body(schedule={"kind": "daily", "time": "00:00", "weekday": None})
    ).schedule.weekday is None


@pytest.mark.parametrize("schedule", [
    {"kind": "weekly", "time": "07:30"},
    {"kind": "weekly", "time": "07:30", "weekday": None},
    {"kind": "weekly", "time": "07:30", "weekday": 7},
    {"kind": "weekly", "time": "07:30", "weekday": "1"},
    {"kind": "weekly", "time": "07:30", "weekday": True},
    {"kind": "daily", "time": "07:30", "weekday": 3},
    {"kind": "hourly", "time": "07:30"},
    {"kind": "daily", "time": "24:00"},
    {"kind": "daily", "time": "7:30"},
    {"kind": "daily", "time": "07:60"},
    {"kind": "daily", "time": "07:30\n"},
    {"kind": "daily", "time": "07:30:00"},
    {"kind": "daily", "time": "０７:３０"},
    {"kind": "daily", "time": 730},
    {"kind": "daily"},
    {"kind": "daily", "time": "07:30", "tz": "Europe/Brussels"},
])
def test_model_refuses_bad_schedules(schedule: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        r.RoutineIn.model_validate(body(schedule=schedule))


@pytest.mark.parametrize("over", [
    {"enabled": "true"}, {"enabled": 1}, {"prompt": ""}, {"prompt": "  \n "},
    {"prompt": "a\x07b"}, {"prompt": "a\x00b"}, {"prompt": "\r\n\r"}, {"prompt": "a\ud800b"},
    {"prompt": "x" * 4001}, {"name": ""}, {"name": "bad/name"}, {"name": "x" * 65},
    {"agent_ref": "x" * 81}, {"agent_ref": 3}, {"extra": SECRET},
])
def test_model_refuses_bad_fields(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as exc:
        r.RoutineIn.model_validate(body(**over))
    assert SECRET not in str([e.get("msg") for e in exc.value.errors()])


@pytest.mark.parametrize("missing", ["name", "agent_ref", "prompt", "schedule", "enabled"])
def test_model_requires_every_key(missing: str) -> None:
    raw = body()
    del raw[missing]
    with pytest.raises(ValidationError):
        r.RoutineIn.model_validate(raw)


def test_prompt_carriage_returns_become_line_feeds() -> None:
    assert r.RoutineIn.model_validate(body(prompt="a\r\nb\rc\n")).prompt == "a\nb\nc\n"
    # Counted after the normalisation: 2,000 CRLF pairs are 2,000 code points.
    assert len(r.RoutineIn.model_validate(body(prompt="x\r\n" * 2000)).prompt) == 4000


def test_prompt_keeps_newline_and_tab_and_counts_code_points() -> None:
    assert r.RoutineIn.model_validate(body(prompt="a\n\tb")).prompt == "a\n\tb"
    assert len(r.RoutineIn.model_validate(body(prompt="x" * 4000)).prompt) == 4000
    # 4,000 code points outside the BMP are 8,000 UTF-16 units: still allowed.
    assert r.RoutineIn.model_validate(body(prompt="\U0001F600" * 4000)).prompt


def test_routines_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CHAT_ROUTINES", raising=False)
    assert r.routines_enabled() is True
    for value, expected in (("0", False), ("1", True), ("", True), (" 0", True),
                            ("false", True), ("00", True)):
        monkeypatch.setenv("CHAT_ROUTINES", value)
        assert r.routines_enabled() is expected, value


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
async def _clean():
    await init_db()
    async with SessionLocal() as s:
        await s.execute(delete(ChatRoutine))
        await s.commit()
    yield
    async with SessionLocal() as s:
        await s.execute(delete(ChatRoutine))
        await s.commit()


def model(**over: Any) -> r.RoutineIn:
    return r.RoutineIn.model_validate(body(**over))


NOW = at(2026, 12, 19, 8)


async def create(principal: str = ALICE, now: datetime = NOW, **over: Any) -> ChatRoutine:
    async with SessionLocal() as s:
        return await rs.create_routine(s, principal, model(**over), now=now)


async def fetch(rid: str) -> ChatRoutine:
    async with SessionLocal() as s:
        return (await s.execute(select(ChatRoutine).where(ChatRoutine.id == rid))).scalar_one()


async def test_create_computes_next_run_and_stores_the_schedule() -> None:
    row = await create()
    stored = await fetch(row.id)
    assert stored.principal == ALICE and stored.name == "Morning report"
    assert stored.name_key == "morning report"
    assert (stored.kind, stored.weekday, stored.minute_of_day) == ("daily", None, 450)
    assert stored.enabled == 1 and stored.failures == 0
    assert aware(stored.next_run_at) == at(2026, 12, 19, 7, 30) + timedelta(days=1)
    assert stored.last_status is None and stored.last_run_at is None


async def test_create_disabled_has_no_next_run() -> None:
    row = await create(enabled=False)
    assert (await fetch(row.id)).next_run_at is None


async def test_owner_scoping() -> None:
    row = await create()
    async with SessionLocal() as s:
        assert await rs.get_routine(s, BOB, row.id) is None
        assert await rs.list_routines(s, BOB) == []
        assert await rs.update_routine(s, BOB, row.id, model(name="Taken"), now=NOW) is None
        assert await rs.delete_routine(s, BOB, row.id) is False
        assert (await rs.get_routine(s, ALICE, row.id)).name == "Morning report"
        assert [x.id for x in await rs.list_routines(s, ALICE)] == [row.id]


async def test_limit_of_five_per_principal() -> None:
    for i in range(rs.MAX_ROUTINES):
        await create(name=f"R{i}")
    with pytest.raises(ValueError) as exc:
        await create(name="One too many")
    assert str(exc.value) == rs.LIMIT_REACHED
    await create(principal=BOB, name="R0")  # another user is not counted


async def test_limit_holds_for_concurrent_creates() -> None:
    for i in range(rs.MAX_ROUTINES - 1):
        await create(name=f"R{i}")
    results = await asyncio.gather(*(create(name=f"C{i}") for i in range(3)),
                                   return_exceptions=True)
    assert sum(isinstance(x, ChatRoutine) for x in results) == 1
    assert all(str(x) == rs.LIMIT_REACHED for x in results if isinstance(x, Exception))
    async with SessionLocal() as s:
        assert len(await rs.list_routines(s, ALICE)) == rs.MAX_ROUTINES


async def test_name_clash_is_case_insensitive_per_principal() -> None:
    await create(name="Report")
    with pytest.raises(ValueError) as exc:
        await create(name="REPORT")
    assert str(exc.value) == rs.NAME_TAKEN
    await create(principal=BOB, name="report")
    other = await create(name="Other")
    async with SessionLocal() as s:
        with pytest.raises(ValueError) as exc:
            await rs.update_routine(s, ALICE, other.id, model(name="report"), now=NOW)
    assert str(exc.value) == rs.NAME_TAKEN
    async with SessionLocal() as s:  # renaming to its own name in another case is fine
        row = await rs.update_routine(s, ALICE, other.id, model(name="OTHER"), now=NOW)
    assert row.name == "OTHER"


async def test_list_is_ordered_by_name() -> None:
    for name in ("beta", "Alpha", "gamma"):
        await create(name=name)
    async with SessionLocal() as s:
        assert [x.name for x in await rs.list_routines(s, ALICE)] == ["Alpha", "beta", "gamma"]


async def test_update_recomputes_only_when_schedule_or_enabled_changes() -> None:
    row = await create()
    first = aware((await fetch(row.id)).next_run_at)
    later = NOW + timedelta(hours=3)
    async with SessionLocal() as s:
        await rs.update_routine(s, ALICE, row.id, model(prompt="Other text."), now=later)
    assert aware((await fetch(row.id)).next_run_at) == first
    async with SessionLocal() as s:
        await rs.update_routine(s, ALICE, row.id, model(
            schedule={"kind": "weekly", "time": "12:00", "weekday": 0}), now=later)
    stored = await fetch(row.id)
    assert (stored.kind, stored.weekday, stored.minute_of_day) == ("weekly", 0, 720)
    assert aware(stored.next_run_at) == at(2026, 12, 21, 12)
    async with SessionLocal() as s:
        await rs.update_routine(s, ALICE, row.id, model(
            enabled=False, schedule={"kind": "weekly", "time": "12:00", "weekday": 0}), now=later)
    stored = await fetch(row.id)
    assert stored.enabled == 0 and stored.next_run_at is None


async def test_enabling_again_resets_failures_and_error() -> None:
    row = await create()
    async with SessionLocal() as s:
        await s.execute(update(ChatRoutine).where(ChatRoutine.id == row.id).values(
            enabled=0, next_run_at=None, failures=5, last_status="disabled",
            last_error="agent_unavailable"))
        await s.commit()
    async with SessionLocal() as s:
        await rs.update_routine(s, ALICE, row.id, model(), now=NOW)
    stored = await fetch(row.id)
    assert (stored.enabled, stored.failures, stored.last_error) == (1, 0, None)
    assert stored.last_status is None
    assert aware(stored.next_run_at) == at(2026, 12, 20, 7, 30)


async def test_delete() -> None:
    row = await create()
    async with SessionLocal() as s:
        assert await rs.delete_routine(s, ALICE, row.id) is True
        assert await rs.delete_routine(s, ALICE, row.id) is False
        assert await rs.get_routine(s, ALICE, row.id) is None


# ---------------------------------------------------------------------------
# The scheduler's functions
# ---------------------------------------------------------------------------
async def set_next(rid: str, when: datetime | None, **values: Any) -> None:
    async with SessionLocal() as s:
        await s.execute(update(ChatRoutine).where(ChatRoutine.id == rid)
                        .values(next_run_at=when, **values))
        await s.commit()


async def test_list_due() -> None:
    now = at(2026, 12, 20, 9)
    due_early = await create(name="early")
    due_late = await create(name="late")
    future = await create(name="future")
    off = await create(name="off")
    running = await create(name="running")
    await set_next(due_early.id, now - timedelta(hours=2))
    await set_next(due_late.id, now)
    await set_next(future.id, now + timedelta(seconds=1))
    await set_next(off.id, now - timedelta(hours=1), enabled=0)
    await set_next(running.id, now - timedelta(hours=1), last_status="running",
                   last_run_at=now - timedelta(minutes=1))
    async with SessionLocal() as s:
        assert [x.id for x in await rs.list_due(s, now)] == [due_early.id, due_late.id]
        assert [x.id for x in await rs.list_due(s, now, limit=1)] == [due_early.id]


async def test_a_running_row_is_due_again_once_stale() -> None:
    now = at(2026, 12, 20, 9)
    row = await create()
    await set_next(row.id, now - timedelta(hours=1), last_status="running",
                   last_run_at=now - rs.STALE_RUNNING - timedelta(seconds=1))
    async with SessionLocal() as s:
        assert [x.id for x in await rs.list_due(s, now)] == [row.id]


async def test_claim_two_claimers_one_wins() -> None:
    now = at(2026, 12, 20, 9)
    row = await create()
    await set_next(row.id, now - timedelta(minutes=5))
    seen = (await fetch(row.id)).next_run_at
    nxt = r.next_occurrence("daily", None, 450, now)

    async def claim() -> bool:
        async with SessionLocal() as s:
            return await rs.claim_due(s, row.id, seen, nxt, now)

    results = await asyncio.gather(claim(), claim())
    assert sorted(results) == [False, True]
    stored = await fetch(row.id)
    assert stored.last_status == "running"
    assert aware(stored.last_run_at) == now and aware(stored.next_run_at) == nxt
    async with SessionLocal() as s:  # the old value no longer matches
        assert await rs.claim_due(s, row.id, seen, nxt, now) is False


async def test_claim_accepts_an_aware_seen_value() -> None:
    now = at(2026, 12, 20, 9)
    row = await create()
    await set_next(row.id, now - timedelta(minutes=5))
    async with SessionLocal() as s:
        assert await rs.claim_due(s, row.id, now - timedelta(minutes=5),
                                  now + timedelta(days=1), now) is True


async def test_claim_refuses_a_disabled_or_running_row() -> None:
    now = at(2026, 12, 20, 9)
    off = await create(name="off")
    running = await create(name="running")
    seen = now - timedelta(minutes=5)
    await set_next(off.id, seen, enabled=0)
    await set_next(running.id, seen, last_status="running", last_run_at=now)
    async with SessionLocal() as s:
        assert await rs.claim_due(s, off.id, seen, now + timedelta(days=1), now) is False
        assert await rs.claim_due(s, running.id, seen, now + timedelta(days=1), now) is False


async def test_finish_run_success_and_failures_and_auto_disable() -> None:
    row = await create()
    async with SessionLocal() as s:
        assert await rs.finish_run(s, row.id, status="failed", error="run_failed",
                                   conversation_id="c1") is True
    stored = await fetch(row.id)
    assert (stored.last_status, stored.last_error, stored.failures) == ("failed", "run_failed", 1)
    assert stored.last_conversation_id == "c1"
    async with SessionLocal() as s:
        await rs.finish_run(s, row.id, status="completed", conversation_id="c2")
    stored = await fetch(row.id)
    assert (stored.last_status, stored.last_error, stored.failures) == ("completed", None, 0)
    for _ in range(rs.MAX_FAILURES - 1):
        async with SessionLocal() as s:
            await rs.finish_run(s, row.id, status="failed", error="timeout")
    stored = await fetch(row.id)
    assert (stored.enabled, stored.failures, stored.last_status) == (1, 4, "failed")
    assert stored.next_run_at is not None
    async with SessionLocal() as s:
        await rs.finish_run(s, row.id, status="failed", error="timeout")
    stored = await fetch(row.id)
    assert (stored.enabled, stored.failures, stored.last_status) == (0, 5, "disabled")
    assert stored.last_error == "timeout" and stored.next_run_at is None


async def test_finish_run_canceled_keeps_failures_and_never_stores_text() -> None:
    row = await create()
    await set_next(row.id, NOW, failures=2)
    async with SessionLocal() as s:
        await rs.finish_run(s, row.id, status="canceled", error="canceled")
    stored = await fetch(row.id)
    assert (stored.last_status, stored.failures) == ("canceled", 2)
    async with SessionLocal() as s:
        await rs.finish_run(s, row.id, status="failed", error=f"Boom {SECRET} https://x")
    assert (await fetch(row.id)).last_error == rs.FALLBACK_ERROR
    async with SessionLocal() as s:
        with pytest.raises(ValueError):
            await rs.finish_run(s, row.id, status="running")
        assert await rs.finish_run(s, "nope", status="completed") is False


async def test_sweep_running_at_startup() -> None:
    a = await create(name="a")
    b = await create(name="b")
    await set_next(a.id, NOW, last_status="running")
    await set_next(b.id, NOW, last_status="completed")
    async with SessionLocal() as s:
        assert await rs.sweep_running_at_startup(s) == 1
    sa, sb = await fetch(a.id), await fetch(b.id)
    assert (sa.last_status, sa.last_error) == ("failed", "interrupted")
    assert (sb.last_status, sb.last_error) == ("completed", None)


async def test_disable_for_agent() -> None:
    ref = "mine:agent-1"
    hit = await create(name="hit", agent_ref=ref)
    run_hit = await create(name="running", agent_ref=ref)
    other_ref = await create(name="other", agent_ref="mine:agent-2")
    other_user = await create(principal=BOB, name="bob", agent_ref=ref)
    await set_next(run_hit.id, NOW, last_status="running")
    async with SessionLocal() as s:
        assert await rs.disable_for_agent(s, ALICE, ref) == 2
    h, rh = await fetch(hit.id), await fetch(run_hit.id)
    assert (h.enabled, h.next_run_at, h.last_status, h.last_error) == \
        (0, None, "disabled", "agent_unavailable")
    assert (rh.enabled, rh.last_status, rh.last_error) == (0, "running", "agent_unavailable")
    assert (await fetch(other_ref.id)).enabled == 1
    assert (await fetch(other_user.id)).enabled == 1


async def test_a_run_ending_on_a_row_switched_off_for_its_agent_keeps_the_reason() -> None:
    ref = "mine:agent-1"
    row = await create(agent_ref=ref)
    await set_next(row.id, NOW, last_status="running", last_run_at=NOW)
    async with SessionLocal() as s:
        assert await rs.disable_for_agent(s, ALICE, ref) == 1
    for status, error in (("completed", None), ("failed", "timeout"), ("canceled", "canceled")):
        async with SessionLocal() as s:
            assert await rs.finish_run(s, row.id, status=status, error=error,
                                       conversation_id="c1") is True
        stored = await fetch(row.id)
        assert (stored.enabled, stored.last_status, stored.last_error) == \
            (0, status, "agent_unavailable"), status


async def test_a_completed_run_still_clears_other_errors() -> None:
    row = await create()
    await set_next(row.id, NOW, enabled=0, last_error="timeout")
    async with SessionLocal() as s:
        await rs.finish_run(s, row.id, status="completed")
    assert (await fetch(row.id)).last_error is None


def test_routine_out_shape() -> None:
    row = ChatRoutine(id="r1", principal=ALICE, name="N", name_key="n", agent_ref=None,
                      prompt="P", kind="weekly", weekday=2, minute_of_day=65, enabled=1,
                      next_run_at=datetime(2026, 12, 23, 1, 5), last_run_at=None,
                      last_status=None, last_error=None, last_conversation_id=None,
                      failures=0, created_at=NOW, updated_at=NOW)
    out = rs.routine_out(row, "Orchestrator")
    assert out == {
        "id": "r1", "name": "N", "agent_ref": None, "agent_name": "Orchestrator",
        "prompt": "P", "schedule": {"kind": "weekly", "time": "01:05", "weekday": 2},
        "enabled": True, "next_run_at": "2026-12-23T01:05:00+00:00", "last_run_at": None,
        "last_status": None, "last_error": None, "last_conversation_id": None,
        "failures": 0,
    }


def test_the_table_is_hana_schema_generation_17() -> None:
    from agents import hana_hdi
    from agents.db import Base

    assert hana_hdi.HANA_SCHEMA_GENERATION >= 17
    files = hana_hdi.artifacts(Base.metadata)
    assert any(p.endswith("chat_routines.hdbtable") for p in files)
    assert any("uq_chat_routines_name" in p for p in files)
    assert 17 in hana_hdi.load_history()
