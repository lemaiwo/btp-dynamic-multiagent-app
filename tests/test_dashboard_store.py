"""Storage of saved web chat dashboards (``agents/webchat/dashboard_store.py``).

Owner-scoped CRUD of ``chat_dashboards`` (at most 50 per principal, checked
in the inserting transaction), the refresh lock (ONE conditional UPDATE
judged by its rowcount, a lock older than 360 s may be taken over), the
outcome of a refresh (a snapshot inserted, the snapshots beyond the newest 10
pruned, nothing written when the row was deleted or swept meanwhile), the
startup sweep and the purge of old snapshots. SQLite does not cascade, so a
delete removes the snapshots itself. Every statement executed here also goes
through the conftest's HANA compile check.

Run:  .venv/bin/python -m pytest tests/test_dashboard_store.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.db import SessionLocal, init_db  # noqa: E402
from agents.webchat import dashboard_store as ds  # noqa: E402
from agents.webchat.dashboard_models import ChatDashboard, ChatDashboardSnapshot  # noqa: E402

UTC = timezone.utc
ALICE = "alice@example.com"
BOB = "bob@example.com"
CONTRACT = {"type": "object", "properties": {"n": {"type": "number"}}}
LAYOUT = {"version": 2, "title": "Sales", "widgets": [
    {"id": "w0", "type": "kpi", "title": "N", "value": "n"}]}


def aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _wipe() -> None:
    async with SessionLocal() as s:
        await s.execute(delete(ChatDashboardSnapshot))
        await s.execute(delete(ChatDashboard))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean():
    await init_db()
    await _wipe()
    yield
    await _wipe()


async def create(principal: str = ALICE, *, first_data: dict | None = None, **kw):
    values = dict(title="Sales", description=None, agent_ref="admin:sales",
                  access="basic", refresh_prompt="Sales of this week",
                  contract=CONTRACT, layout=LAYOUT, refresh_mode="manual",
                  stale_after_minutes=60, source_conversation_id=None)
    values.update(kw)
    async with SessionLocal() as s:
        return await ds.create(s, principal, first_data=first_data, **values)


async def fetch(did: str) -> ChatDashboard | None:
    async with SessionLocal() as s:
        return await s.get(ChatDashboard, did)


async def snapshots(did: str) -> list[ChatDashboardSnapshot]:
    async with SessionLocal() as s:
        return list((await s.execute(
            select(ChatDashboardSnapshot).where(ChatDashboardSnapshot.dashboard_id == did)
            .order_by(ChatDashboardSnapshot.created_at)
        )).scalars().all())


async def claim(did: str, principal: str = ALICE,
                now: datetime | None = None) -> datetime | None:
    async with SessionLocal() as s:
        return await ds.claim_refresh(s, principal, did, now=now)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
def test_constants_are_the_contract():
    assert (ds.MAX_DASHBOARDS, ds.MAX_SNAPSHOTS, ds.STALE_LOCK_SECONDS,
            ds.MAX_SNAPSHOT_BYTES) == (50, 10, 360, 1024 * 1024)
    assert ds.LIMIT_TEXT == "You can have at most 50 dashboards"


# ---------------------------------------------------------------------------
# Create, read, list
# ---------------------------------------------------------------------------
async def test_create_stores_the_definition_as_json():
    row = await create(description="Weekly", stale_after_minutes=30, refresh_mode="on_open",
                       source_conversation_id="c-1")
    stored = await fetch(row.id)
    assert stored.principal == ALICE and stored.title == "Sales"
    assert json.loads(stored.contract_json) == CONTRACT
    assert json.loads(stored.layout_json) == LAYOUT
    assert (stored.description, stored.refresh_mode, stored.stale_after_minutes,
            stored.source_conversation_id) == ("Weekly", "on_open", 30, "c-1")
    assert (stored.revision, stored.refresh_status, stored.last_refresh_status,
            stored.template) == (1, "idle", "never", None)
    assert await snapshots(row.id) == []


async def test_create_takes_layout_and_contract_as_text_unchanged():
    text = json.dumps(LAYOUT, separators=(",", ":"))
    row = await create(layout=text, contract=json.dumps(CONTRACT))
    stored = await fetch(row.id)
    assert stored.layout_json == text
    assert json.loads(stored.contract_json) == CONTRACT


async def test_create_with_first_data_stores_snapshot_zero():
    row = await create(first_data={"n": 3})
    snaps = await snapshots(row.id)
    assert len(snaps) == 1 and json.loads(snaps[0].data_json) == {"n": 3}
    assert snaps[0].model is None
    async with SessionLocal() as s:
        newest = await ds.newest_snapshot(s, ALICE, row.id)
        assert newest is not None and newest.id == snaps[0].id
        assert await ds.newest_snapshot(s, BOB, row.id) is None


@pytest.mark.parametrize("field, value", [
    ("title", ""), ("title", "x" * 121), ("title", "\U0001F600" * 61), ("title", 3),
    ("description", "x" * 301), ("agent_ref", "x" * 81), ("agent_ref", ""),
    ("access", "root"), ("refresh_mode", "always"), ("refresh_prompt", ""),
    ("stale_after_minutes", 4), ("stale_after_minutes", 10_081),
    ("stale_after_minutes", True), ("stale_after_minutes", "60"),
])
async def test_create_refuses_what_the_columns_cannot_hold(field, value):
    with pytest.raises(ds.DashboardRefused) as exc:
        await create(**{field: value})
    assert exc.value.field == field
    assert repr(value) not in exc.value.detail
    async with SessionLocal() as s:
        assert (await s.execute(select(func.count()).select_from(ChatDashboard))).scalar_one() == 0


async def test_first_data_that_is_not_plain_json_or_too_large_is_refused():
    with pytest.raises(ds.DashboardRefused):
        await create(first_data={"n": float("nan")})
    with pytest.raises(ds.DashboardRefused):
        await create(first_data={"n": "x" * ds.MAX_SNAPSHOT_BYTES})
    async with SessionLocal() as s:
        assert (await s.execute(select(func.count()).select_from(ChatDashboard))).scalar_one() == 0


async def test_get_owned_is_owner_scoped_and_checks_the_id_form():
    row = await create()
    async with SessionLocal() as s:
        assert (await ds.get_owned(s, ALICE, row.id)).id == row.id
        assert await ds.get_owned(s, BOB, row.id) is None
        for bad in ("", "x" * 37, row.id.upper(), "abc'--", None, 5, "g" * 10):
            assert await ds.get_owned(s, ALICE, bad) is None


async def test_list_for_is_owner_scoped_newest_first():
    a = await create(title="A")
    b = await create(title="B")
    await create(BOB, title="C")
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == a.id)
                        .values(updated_at=datetime(2026, 1, 2, tzinfo=UTC)))
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == b.id)
                        .values(updated_at=datetime(2026, 1, 1, tzinfo=UTC)))
        await s.commit()
        assert [d.title for d in await ds.list_for(s, ALICE)] == ["A", "B"]
        assert [d.title for d in await ds.list_for(s, BOB)] == ["C"]
        assert await ds.list_for(s, "nobody@example.com") == []


# ---------------------------------------------------------------------------
# The limit
# ---------------------------------------------------------------------------
async def test_the_fifty_first_dashboard_is_refused_per_user():
    for i in range(ds.MAX_DASHBOARDS):
        await create(title=f"D{i}")
    with pytest.raises(ds.DashboardRefused) as exc:
        await create(title="one more")
    assert (exc.value.field, exc.value.detail) == ("limit", ds.LIMIT_TEXT)
    await create(BOB, title="Bob's first")
    async with SessionLocal() as s:
        assert len(await ds.list_for(s, ALICE)) == ds.MAX_DASHBOARDS


async def test_concurrent_creates_at_the_limit_pass_once():
    for i in range(ds.MAX_DASHBOARDS - 1):
        await create(title=f"D{i}")
    results = await asyncio.gather(*(create(title=f"N{i}") for i in range(5)),
                                   return_exceptions=True)
    assert sum(1 for r in results if isinstance(r, ChatDashboard)) == 1
    assert all(isinstance(r, (ChatDashboard, ds.DashboardRefused)) for r in results)
    async with SessionLocal() as s:
        assert len(await ds.list_for(s, ALICE)) == ds.MAX_DASHBOARDS


# ---------------------------------------------------------------------------
# Patch
# ---------------------------------------------------------------------------
async def test_patch_applies_changes_and_bumps_revision():
    row = await create()
    async with SessionLocal() as s:
        out = await ds.patch(s, ALICE, row.id, row.updated_at, {
            "title": "Renamed", "description": None, "refresh_mode": "on_open",
            "stale_after_minutes": 15, "agent_ref": "mine:abc", "access": "advanced",
            "refresh_prompt": "New", "layout": {**LAYOUT, "title": "Renamed"}})
    assert isinstance(out, ChatDashboard)
    stored = await fetch(row.id)
    assert (stored.title, stored.description, stored.refresh_mode, stored.stale_after_minutes,
            stored.agent_ref, stored.access, stored.refresh_prompt, stored.revision) == \
        ("Renamed", None, "on_open", 15, "mine:abc", "advanced", "New", 2)
    assert json.loads(stored.layout_json)["title"] == "Renamed"
    assert aware(stored.updated_at) > aware(row.updated_at)


async def test_patch_compares_the_stamp_as_an_instant():
    row = await create()
    other_zone = aware(row.updated_at).astimezone(timezone(timedelta(hours=2)))
    async with SessionLocal() as s:
        assert isinstance(await ds.patch(s, ALICE, row.id, other_zone, {"title": "T"}),
                          ChatDashboard)


async def test_patch_with_a_moved_stamp_is_stale_and_changes_nothing():
    row = await create()
    async with SessionLocal() as s:
        out = await ds.patch(s, ALICE, row.id, aware(row.updated_at) - timedelta(seconds=1),
                             {"title": "Lost"})
    assert out == "stale"
    stored = await fetch(row.id)
    assert (stored.title, stored.revision) == ("Sales", 1)


async def test_patch_of_another_users_dashboard_is_none():
    row = await create()
    async with SessionLocal() as s:
        assert await ds.patch(s, BOB, row.id, row.updated_at, {"title": "Mine"}) is None
        assert await ds.patch(s, ALICE, "not-an-id!", row.updated_at, {"title": "x"}) is None
    assert (await fetch(row.id)).title == "Sales"


@pytest.mark.parametrize("changes", [
    {"principal": BOB}, {"refresh_status": "idle"}, {"contract": CONTRACT},
    {"title": ""}, {"refresh_mode": "never"},
])
async def test_patch_refuses_unknown_keys_and_bad_values(changes):
    row = await create()
    async with SessionLocal() as s:
        with pytest.raises(ds.DashboardRefused):
            await ds.patch(s, ALICE, row.id, row.updated_at, changes)
    stored = await fetch(row.id)
    assert (stored.principal, stored.title, stored.revision) == (ALICE, "Sales", 1)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------
async def test_delete_removes_the_snapshots_and_the_row():
    row = await create(first_data={"n": 1})
    keep = await create(first_data={"n": 2})
    async with SessionLocal() as s:
        assert await ds.delete(s, BOB, row.id) is False
        assert await fetch(row.id) is not None and len(await snapshots(row.id)) == 1
        assert await ds.delete(s, ALICE, row.id) is True
        assert await ds.delete(s, ALICE, row.id) is False
    assert await fetch(row.id) is None
    async with SessionLocal() as s:
        orphans = (await s.execute(select(func.count()).select_from(ChatDashboardSnapshot)
                                   .where(ChatDashboardSnapshot.dashboard_id == row.id))
                   ).scalar_one()
    assert orphans == 0
    assert len(await snapshots(keep.id)) == 1


# ---------------------------------------------------------------------------
# The refresh lock
# ---------------------------------------------------------------------------
async def test_claim_refresh_once_then_refused():
    row = await create()
    assert await claim(row.id, BOB) is None
    assert await claim(row.id) is not None
    assert await claim(row.id) is None
    stored = await fetch(row.id)
    assert stored.refresh_status == "running" and stored.refresh_started_at is not None


async def test_a_lock_older_than_360_seconds_is_taken_over():
    row = await create()
    start = datetime.now(UTC) - timedelta(seconds=400)
    assert await claim(row.id, now=start) is not None
    assert await claim(row.id, now=start + timedelta(seconds=359)) is None
    assert await claim(row.id) is not None
    assert aware((await fetch(row.id)).refresh_started_at) > start


async def test_finish_ok_stores_the_snapshot_and_frees_the_lock():
    row = await create(first_data={"n": 1})
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == row.id)
                        .values(last_refresh_error="timeout"))
        await s.commit()
        assert await ds.finish_ok(s, row.id, "run-1", json.dumps({"n": 2}), "model-a",
                                  claimed_at=stamp) is True
    stored = await fetch(row.id)
    assert (stored.refresh_status, stored.last_refresh_status, stored.last_refresh_error) == \
        ("idle", "ok", None)
    assert stored.last_refreshed_at is not None
    snaps = await snapshots(row.id)
    assert [s.id for s in snaps][-1] == "run-1" and snaps[-1].model == "model-a"
    async with SessionLocal() as s:
        assert (await ds.newest_snapshot(s, ALICE, row.id)).id == "run-1"


async def test_finish_ok_without_a_running_lock_writes_nothing():
    row = await create()
    async with SessionLocal() as s:
        assert await ds.finish_ok(s, row.id, "run-1", "{}", None,
                                  claimed_at=datetime.now(UTC)) is False
    assert await snapshots(row.id) == []
    assert (await fetch(row.id)).last_refresh_status == "never"


async def test_finish_ok_on_a_deleted_dashboard_writes_nothing():
    row = await create()
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        assert await ds.delete(s, ALICE, row.id) is True
    async with SessionLocal() as s:
        assert await ds.finish_ok(s, row.id, "run-1", "{}", None, claimed_at=stamp) is False
        assert (await s.execute(select(func.count()).select_from(ChatDashboardSnapshot))
                ).scalar_one() == 0


async def test_finish_ok_refuses_a_snapshot_over_one_mib():
    row = await create()
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        with pytest.raises(ds.DashboardRefused):
            await ds.finish_ok(s, row.id, "run-1", '"' + "x" * ds.MAX_SNAPSHOT_BYTES + '"', None,
                               claimed_at=stamp)
    assert (await fetch(row.id)).refresh_status == "running"


async def test_prune_keeps_exactly_the_newest_ten():
    row = await create()
    base = datetime.now(UTC) - timedelta(hours=1)
    for i in range(11):
        when = base + timedelta(minutes=i)
        stamp = await claim(row.id, now=when)
        assert stamp is not None
        async with SessionLocal() as s:
            assert await ds.finish_ok(s, row.id, f"run-{i:02d}", json.dumps({"n": i}), None,
                                      claimed_at=stamp, now=when) is True
    snaps = await snapshots(row.id)
    assert [s.id for s in snaps] == [f"run-{i:02d}" for i in range(1, 11)]


async def test_prune_touches_only_this_dashboard():
    a = await create()
    b = await create(first_data={"n": 0})
    base = datetime.now(UTC) - timedelta(hours=1)
    for i in range(11):
        when = base + timedelta(minutes=i)
        stamp = await claim(a.id, now=when)
        async with SessionLocal() as s:
            await ds.finish_ok(s, a.id, f"a-{i:02d}", "{}", None, claimed_at=stamp, now=when)
    assert len(await snapshots(b.id)) == 1


async def test_finish_failed_keeps_the_previous_snapshot():
    row = await create(first_data={"n": 1})
    before = await snapshots(row.id)
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        assert await ds.finish_failed(s, row.id, "timeout", claimed_at=stamp) is True
        assert await ds.finish_failed(s, row.id, "timeout", claimed_at=stamp) is False
    stored = await fetch(row.id)
    assert (stored.refresh_status, stored.last_refresh_status, stored.last_refresh_error) == \
        ("idle", "failed", "timeout")
    assert [s.id for s in await snapshots(row.id)] == [s.id for s in before]


@pytest.mark.parametrize("code", ["Some text with spaces", "not_a_known_code", "", None])
async def test_finish_failed_stores_only_a_known_code(code):
    row = await create()
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        assert await ds.finish_failed(s, row.id, code, claimed_at=stamp) is True
    assert (await fetch(row.id)).last_refresh_error == "run_failed"


@pytest.mark.parametrize("code", sorted(ds.ERROR_CODES))
async def test_every_contract_code_is_stored(code):
    row = await create()
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        assert await ds.finish_failed(s, row.id, code, claimed_at=stamp) is True
    assert (await fetch(row.id)).last_refresh_error == code


def test_the_error_codes_are_the_contract():
    assert ds.ERROR_CODES == frozenset({
        "sign_in_needed", "agent_unavailable", "invalid_data", "no_result", "timeout",
        "model_unavailable", "run_failed", "interrupted", "canceled"})


# ---------------------------------------------------------------------------
# A finish belongs to its claim (fix round 1)
# ---------------------------------------------------------------------------
async def _takeover(row_id: str) -> tuple[datetime, datetime]:
    """Run A claims 400 s ago and hangs; run B takes the stale lock now."""
    first = await claim(row_id, now=datetime.now(UTC) - timedelta(seconds=400))
    second = await claim(row_id)
    assert first is not None and second is not None and second != first
    return first, second


async def test_claim_answers_the_stamp_it_wrote():
    row = await create()
    stamp = await claim(row.id)
    assert aware((await fetch(row.id)).refresh_started_at) == stamp


async def test_a_late_finish_ok_of_a_taken_over_claim_writes_nothing():
    row = await create(first_data={"n": 0})
    first, second = await _takeover(row.id)
    async with SessionLocal() as s:
        assert await ds.finish_ok(s, row.id, "run-a", '{"n": 1}', None, claimed_at=first) is False
    stored = await fetch(row.id)
    assert (stored.refresh_status, stored.last_refresh_status) == ("running", "never")
    assert aware(stored.refresh_started_at) == second
    assert "run-a" not in [s.id for s in await snapshots(row.id)]
    async with SessionLocal() as s:
        assert await ds.finish_ok(s, row.id, "run-b", '{"n": 2}', None, claimed_at=second) is True
    assert (await fetch(row.id)).last_refresh_status == "ok"
    assert [s.id for s in await snapshots(row.id)][-1] == "run-b"


async def test_a_late_finish_failed_of_a_taken_over_claim_changes_nothing():
    row = await create()
    first, second = await _takeover(row.id)
    async with SessionLocal() as s:
        assert await ds.finish_failed(s, row.id, "timeout", claimed_at=first) is False
    stored = await fetch(row.id)
    assert (stored.refresh_status, stored.last_refresh_status, stored.last_refresh_error) == \
        ("running", "never", None)
    async with SessionLocal() as s:
        assert await ds.finish_failed(s, row.id, "timeout", claimed_at=second) is True
    assert (await fetch(row.id)).last_refresh_error == "timeout"


async def test_a_claim_is_never_stamped_at_or_before_the_stored_stamp():
    row = await create()
    later = ds.claim_stamp(datetime.now(UTC) + timedelta(minutes=5))
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == row.id)
                        .values(refresh_started_at=later))
        await s.commit()
    assert await claim(row.id) is None
    assert await claim(row.id, now=later) is None
    # Stamps are whole milliseconds: the same millisecond is not later.
    assert await claim(row.id, now=later + timedelta(microseconds=999)) is None
    assert await claim(row.id, now=later + timedelta(milliseconds=1)) is not None


async def test_a_running_row_without_a_start_stamp_can_be_claimed():
    row = await create()
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == row.id)
                        .values(refresh_status="running", refresh_started_at=None))
        await s.commit()
    assert await claim(row.id) is not None
    assert await claim(row.id, BOB) is None


async def test_prune_never_deletes_the_snapshot_just_stored():
    row = await create()
    ahead = datetime.now(UTC) + timedelta(hours=1)
    async with SessionLocal() as s:
        for i in range(ds.MAX_SNAPSHOTS):
            s.add(ChatDashboardSnapshot(id=f"ahead-{i:02d}", dashboard_id=row.id,
                                        created_at=ahead + timedelta(minutes=i), data_json="{}"))
        await s.commit()
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        assert await ds.finish_ok(s, row.id, "run-now", "{}", None, claimed_at=stamp) is True
    ids = {s.id for s in await snapshots(row.id)}
    assert "run-now" in ids and len(ids) == ds.MAX_SNAPSHOTS
    assert "ahead-00" not in ids


async def test_an_agent_ref_is_counted_in_utf16_units():
    with pytest.raises(ds.DashboardRefused) as exc:
        await create(agent_ref="admin:" + "\U0001F600" * 40)
    assert exc.value.field == "agent_ref"
    await create(agent_ref="admin:" + "\U0001F600" * 37)


class _Failing:
    """A session whose statements fail, to see the rollback."""

    def __init__(self) -> None:
        self.rolled_back = False

    def get_bind(self):
        class _Bind:
            class dialect:
                name = "sqlite"
        return _Bind()

    async def execute(self, *a, **k):
        raise RuntimeError("database gone")

    async def commit(self):
        raise AssertionError("no commit after a failure")

    async def rollback(self):
        self.rolled_back = True


@pytest.mark.parametrize("call", [
    lambda s: ds.claim_refresh(s, ALICE, "a" * 36),
    lambda s: ds.finish_failed(s, "a" * 36, "timeout", claimed_at=datetime.now(UTC)),
    lambda s: ds.sweep_running_at_startup(s),
    lambda s: ds.purge_snapshots_older_than(s, 30),
])
async def test_a_failed_statement_rolls_back(call):
    session = _Failing()
    with pytest.raises(RuntimeError):
        await call(session)
    assert session.rolled_back is True


# ---------------------------------------------------------------------------
# Sweep and purge
# ---------------------------------------------------------------------------
async def test_sweep_running_at_startup():
    running = await create(title="running")
    idle = await create(title="idle")
    other = await create(BOB, title="bob")
    await claim(running.id)
    await claim(other.id, BOB)
    assert await ds.sweep_running_at_startup() == 2
    r, i, o = await fetch(running.id), await fetch(idle.id), await fetch(other.id)
    assert (r.refresh_status, r.last_refresh_status, r.last_refresh_error) == \
        ("idle", "failed", "interrupted")
    assert (o.refresh_status, o.last_refresh_error) == ("idle", "interrupted")
    assert (i.refresh_status, i.last_refresh_status, i.last_refresh_error) == \
        ("idle", "never", None)
    assert await ds.sweep_running_at_startup() == 0


async def test_purge_deletes_old_snapshots_and_keeps_definitions():
    row = await create(first_data={"n": 0})
    old = datetime.now(UTC) - timedelta(days=40)
    stamp = await claim(row.id, now=old)
    async with SessionLocal() as s:
        await ds.finish_ok(s, row.id, "old-run", "{}", None, claimed_at=stamp, now=old)
        await s.execute(update(ChatDashboardSnapshot)
                        .where(ChatDashboardSnapshot.id != "old-run")
                        .values(created_at=datetime.now(UTC) - timedelta(days=1)))
        await s.commit()
    async with SessionLocal() as s:
        assert await ds.purge_snapshots_older_than(s, 0) == 0
        assert await ds.purge_snapshots_older_than(s, 30) == 1
    assert [s.id for s in await snapshots(row.id)] != ["old-run"]
    assert len(await snapshots(row.id)) == 1
    assert await fetch(row.id) is not None


# ---------------------------------------------------------------------------
# The claim stamp is matched as the millisecond it names (final fix round)
# ---------------------------------------------------------------------------
async def test_a_claim_stamp_is_whole_milliseconds():
    row = await create()
    stamp = await claim(row.id, now=datetime(2026, 12, 28, 10, 0, 0, 123456, tzinfo=UTC))
    assert stamp == datetime(2026, 12, 28, 10, 0, 0, 123000, tzinfo=UTC)
    assert aware((await fetch(row.id)).refresh_started_at) == stamp


async def test_a_finish_matches_a_stamp_read_back_in_another_sub_millisecond_form():
    """As a database that stores more (or rounds) digits would hand it back:
    the finish still finds its own claim, and nothing outside the
    millisecond."""
    row = await create()
    stamp = await claim(row.id)
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == row.id)
                        .values(refresh_started_at=stamp + timedelta(microseconds=400)))
        await s.commit()
        assert await ds.finish_failed(s, row.id, "timeout",
                                      claimed_at=stamp - timedelta(milliseconds=1)) is False
        assert await ds.finish_failed(s, row.id, "timeout",
                                      claimed_at=stamp + timedelta(milliseconds=1)) is False
        assert await ds.finish_failed(s, row.id, "timeout", claimed_at=stamp) is True


def test_claim_matches_is_the_same_millisecond():
    stamp = datetime(2026, 12, 28, 10, 0, 0, 5000, tzinfo=UTC)
    assert ds.claim_matches(stamp, stamp)
    assert ds.claim_matches(stamp.replace(tzinfo=None) + timedelta(microseconds=999), stamp)
    assert not ds.claim_matches(stamp + timedelta(milliseconds=1), stamp)
    assert not ds.claim_matches(stamp - timedelta(microseconds=1), stamp)
    assert not ds.claim_matches(None, stamp)
