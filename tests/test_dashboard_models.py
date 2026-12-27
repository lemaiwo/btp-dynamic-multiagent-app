"""The two dashboard tables (``agents/webchat/dashboard_models.py``, HANA
schema generation 23): their columns, defaults and indexes as ``create_all``
makes them on SQLite, the NOT NULL columns pinned without a server default,
and the ledger source ``dashboard``. The HDI artifacts they generate are
checked in ``tests/test_hana_hdi.py`` (generation 23).

Run:  python -m pytest tests/test_dashboard_models.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from sqlalchemy import delete, inspect, select, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()

from agents import db  # noqa: E402
from agents.db import SessionLocal, engine, init_db  # noqa: E402
from agents.webchat.dashboard_models import (  # noqa: E402
    ChatDashboard,
    ChatDashboardSnapshot,
)

DASHBOARD_COLUMNS = [
    "id", "principal", "title", "description", "agent_ref", "access", "template",
    "refresh_prompt", "contract_json", "layout_json", "revision", "refresh_mode",
    "stale_after_minutes", "source_conversation_id", "refresh_status",
    "refresh_started_at", "last_refreshed_at", "last_refresh_status",
    "last_refresh_error", "created_at", "updated_at",
]
SNAPSHOT_COLUMNS = ["id", "dashboard_id", "created_at", "data_json", "model"]

PINNED = {
    "chat_dashboards.principal", "chat_dashboards.title", "chat_dashboards.agent_ref",
    "chat_dashboards.refresh_prompt", "chat_dashboards.contract_json",
    "chat_dashboards.layout_json", "chat_dashboard_snapshots.dashboard_id",
    "chat_dashboard_snapshots.data_json",
}


@pytest.fixture(autouse=True)
async def clean():
    await init_db()
    async with SessionLocal() as session:
        await session.execute(delete(ChatDashboardSnapshot))
        await session.execute(delete(ChatDashboard))
        await session.commit()
    yield


async def _inspect(fn):
    async with engine.connect() as conn:
        return await conn.run_sync(lambda sync: fn(inspect(sync)))


async def test_create_all_makes_chat_dashboards_with_the_contract_columns():
    columns = await _inspect(lambda i: i.get_columns("chat_dashboards"))
    assert [c["name"] for c in columns] == DASHBOARD_COLUMNS
    by_name = {c["name"]: c for c in columns}
    nullable = {"description", "template", "source_conversation_id", "refresh_started_at",
                "last_refreshed_at", "last_refresh_error"}
    for name, column in by_name.items():
        if name == "id":
            continue
        assert column["nullable"] is (name in nullable), name
    assert (await _inspect(lambda i: i.get_pk_constraint("chat_dashboards")))[
        "constrained_columns"] == ["id"]
    indexes = await _inspect(lambda i: i.get_indexes("chat_dashboards"))
    assert {(ix["name"], tuple(ix["column_names"])) for ix in indexes} == {
        ("ix_chat_dashboards_principal", ("principal",))}


async def test_create_all_makes_chat_dashboard_snapshots_with_its_key_and_indexes():
    columns = await _inspect(lambda i: i.get_columns("chat_dashboard_snapshots"))
    assert [c["name"] for c in columns] == SNAPSHOT_COLUMNS
    by_name = {c["name"]: c for c in columns}
    assert by_name["model"]["nullable"] is True
    assert by_name["dashboard_id"]["nullable"] is False
    assert by_name["data_json"]["nullable"] is False
    indexes = await _inspect(lambda i: i.get_indexes("chat_dashboard_snapshots"))
    assert {(ix["name"], tuple(ix["column_names"])) for ix in indexes} == {
        ("ix_chat_dashboard_snapshots_dashboard_id", ("dashboard_id",)),
        ("ix_chat_dashboard_snapshots_created_at", ("created_at",)),
    }
    keys = await _inspect(lambda i: i.get_foreign_keys("chat_dashboard_snapshots"))
    assert [(k["constrained_columns"], k["referred_table"], k["referred_columns"],
             (k.get("options") or {}).get("ondelete")) for k in keys] == [
        (["dashboard_id"], "chat_dashboards", ["id"], "CASCADE")]


async def test_the_server_defaults_fill_a_row_written_without_them():
    """A row inserted by plain SQL (as HDI fills a column added to rows)
    gets every contract default from the database itself."""
    async with SessionLocal() as session:
        await session.execute(text(
            "INSERT INTO chat_dashboards (id, principal, title, agent_ref, refresh_prompt, "
            "contract_json, layout_json) VALUES ('d1', 'user@example.com', 'T', 'admin:a', "
            "'p', '{}', '{}')"))
        await session.commit()
        row = (await session.execute(select(ChatDashboard))).scalar_one()
    assert (row.access, row.revision, row.refresh_mode, row.stale_after_minutes,
            row.refresh_status, row.last_refresh_status) == (
        "basic", 1, "manual", 60, "idle", "never")
    assert row.template is None and row.last_refresh_error is None
    assert row.created_at is not None and row.updated_at is not None


async def test_the_orm_defaults_give_a_uuid_and_aware_stamps():
    async with SessionLocal() as session:
        dashboard = ChatDashboard(principal="user@example.com", title="T", agent_ref="admin:a",
                                  refresh_prompt="p", contract_json="{}", layout_json="{}")
        session.add(dashboard)
        await session.flush()
        snapshot = ChatDashboardSnapshot(id="run-1", dashboard_id=dashboard.id,
                                         data_json="{}", model="gpt-4o")
        session.add(snapshot)
        await session.commit()
        assert len(dashboard.id) == 36 and dashboard.id.count("-") == 4
        assert dashboard.revision == 1 and dashboard.access == "basic"
        assert dashboard.created_at is not None
        assert snapshot.created_at is not None


def test_the_not_null_fixture_lists_exactly_the_eight_dashboard_columns():
    pinned = set(json.loads(
        (ROOT / "tests" / "fixtures" / "hana" / "not_null_without_default.json").read_text()))
    ours = {p for p in pinned if p.startswith(("chat_dashboards.", "chat_dashboard_snapshots."))}
    assert ours == PINNED


def test_the_ledger_knows_the_dashboard_source():
    assert db.LEDGER_SOURCES == ("job", "workflow_step", "chat", "dashboard")
