"""Storage of the per-agent SAP Joule switch ``agent_configs.expose_joule``.

The switch follows ``expose_invoke``: NOT NULL with ``server_default "0"``,
stored 1 only for the JSON boolean ``true`` (a hand-written ``"true"`` is no
switch), kept when a writer does not carry it, and refused without an
``api_slug`` (the Joule routes address an agent by its slug).

Run:  .venv/bin/python -m pytest tests/test_joule_switch_storage.py -q
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import pytest  # noqa: E402
from sqlalchemy import delete  # noqa: E402

from agents.db import (  # noqa: E402
    AgentConfig,
    SessionLocal,
    get_agent_by_name,
    init_db,
    upsert_agent,
)

PREFIX = "joule-sw-"
SERVERS = [{"url": "https://joule-sw.example.com/mcp", "auth_mode": "none"}]


@pytest.fixture
async def db():
    await init_db()
    yield
    async with SessionLocal() as s:
        await s.execute(delete(AgentConfig).where(AgentConfig.name.like(PREFIX + "%")))
        await s.commit()


async def _write(name: str, **kw):
    async with SessionLocal() as s:
        return await upsert_agent(
            s, name=PREFIX + name, description="d", instructions="i",
            mcp_servers=SERVERS, **kw,
        )


async def _row(name: str) -> AgentConfig:
    async with SessionLocal() as s:
        row = await get_agent_by_name(s, PREFIX + name)
        assert row is not None
        return row


async def test_true_is_stored_and_answered(db):
    await _write("on", expose_joule=True, api_slug="joule-sw-a1")
    row = await _row("on")
    assert row.expose_joule == 1
    assert row.to_dict()["expose_joule"] is True
    assert row.to_export()["expose_joule"] is True


async def test_a_string_is_no_switch(db):
    await _write("str", expose_joule="true", api_slug="joule-sw-a2")
    row = await _row("str")
    assert row.expose_joule == 0
    assert row.to_dict()["expose_joule"] is False


async def test_an_update_without_the_key_keeps_it(db):
    await _write("keep", expose_joule=True, api_slug="joule-sw-a3")
    await _write("keep", api_slug="joule-sw-a3")
    assert (await _row("keep")).expose_joule == 1
    await _write("keep", expose_joule=False, api_slug="joule-sw-a3")
    assert (await _row("keep")).expose_joule == 0


async def test_needs_an_api_slug(db):
    with pytest.raises(ValueError) as info:
        await _write("noslug", expose_joule=True)
    assert str(info.value) == "expose_joule requires an api_slug"
    async with SessionLocal() as s:
        assert await get_agent_by_name(s, PREFIX + "noslug") is None


async def test_a_new_row_defaults_to_off(db):
    await _write("new")
    row = await _row("new")
    assert row.expose_joule == 0
    assert row.to_dict()["expose_joule"] is False
    assert row.to_export()["expose_joule"] is False


def test_column_is_not_null_with_server_default():
    col = AgentConfig.__table__.c.expose_joule
    assert col.nullable is False
    assert col.server_default is not None
    assert str(col.server_default.arg) == "0"
