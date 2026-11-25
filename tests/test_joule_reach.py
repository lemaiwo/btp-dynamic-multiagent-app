"""Reach rules of the per-agent SAP Joule switch ``expose_joule``.

An agent whose ``builtin:bitbucket`` entry approves, and an agent with any
``builtin:hana`` entry (with or without ``allow_select``), is never exposed to
SAP Joule: storage (``check_bitbucket_approver_reach`` / ``check_hana_reach``,
called by ``upsert_agent``) and the admin gate (``AgentPayload``) refuse it
with a fixed text that names the field and the rule, never a value.

Run:  .venv/bin/python -m pytest tests/test_joule_reach.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import delete  # noqa: E402

from agents.db import (  # noqa: E402
    BITBUCKET_APPROVER_JOULE_MESSAGE,
    HANA_JOULE_MESSAGE,
    AgentConfig,
    SessionLocal,
    get_agent_by_name,
    init_db,
    upsert_agent,
)

PREFIX = "joule-reach-"
BB_DEST = "BB_SECRET_DEST_X1"
BB_WORKSPACE = "secret-ws-x1"
HANA_DEST = "HANA_SECRET_DEST_X1"
HANA_SYSTEM = "secretsys"
VALUES = (BB_DEST, BB_WORKSPACE, HANA_DEST, HANA_SYSTEM)

APPROVING = {
    "url": "builtin:bitbucket", "auth_mode": "destination",
    "oauth": {"destination": BB_DEST, "workspace": BB_WORKSPACE,
              "allow_comment": True, "allow_approve": True},
}
HANA_READING = {
    "url": "builtin:hana", "auth_mode": "destination",
    "oauth": {"systems": [{"name": HANA_SYSTEM, "destination": HANA_DEST}]},
}
HANA_SELECTING = {**HANA_READING, "oauth": {**HANA_READING["oauth"], "allow_select": True}}
PLAIN = {"url": "https://joule-reach.example.com/mcp", "auth_mode": "none"}

CASES = [
    (APPROVING, BITBUCKET_APPROVER_JOULE_MESSAGE),
    (HANA_READING, HANA_JOULE_MESSAGE),
    (HANA_SELECTING, HANA_JOULE_MESSAGE),
]


def _copy(server: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(server))


@pytest.fixture
async def db():
    await init_db()
    yield
    async with SessionLocal() as s:
        await s.execute(delete(AgentConfig).where(AgentConfig.name.like(PREFIX + "%")))
        await s.commit()


async def _write(name: str, server: dict[str, Any], **kw: Any) -> None:
    async with SessionLocal() as s:
        await upsert_agent(
            s, name=PREFIX + name, description="d", instructions="i",
            mcp_servers=[_copy(server)], expose_chat=False, **kw,
        )


def test_the_messages_name_the_field_and_the_rule():
    assert BITBUCKET_APPROVER_JOULE_MESSAGE.startswith("expose_joule:")
    assert "allow_approve" in BITBUCKET_APPROVER_JOULE_MESSAGE
    assert HANA_JOULE_MESSAGE.startswith("expose_joule:")
    assert "builtin:hana entry" in HANA_JOULE_MESSAGE


@pytest.mark.parametrize("server,message", CASES)
async def test_storage_refuses_joule(db, server, message):
    with pytest.raises(ValueError) as exc:
        await _write("refused", server, expose_joule=True, api_slug="joule-reach-r1")
    text = str(exc.value)
    assert text == message
    for value in VALUES:
        assert value not in text
    async with SessionLocal() as s:
        assert await get_agent_by_name(s, PREFIX + "refused") is None


@pytest.mark.parametrize("server,message", CASES)
async def test_storage_refuses_turning_joule_on_later(db, server, message):
    await _write("later", server, api_slug="joule-reach-r2")
    with pytest.raises(ValueError) as exc:
        await _write("later", server, expose_joule=True)
    assert str(exc.value) == message


@pytest.mark.parametrize("server,_message", CASES)
async def test_storage_keeps_the_entry_without_joule(db, server, _message):
    await _write("off", server, expose_joule=False, api_slug="joule-reach-r3")
    async with SessionLocal() as s:
        row = await get_agent_by_name(s, PREFIX + "off")
    assert row is not None and row.expose_joule == 0


async def test_storage_accepts_a_plain_agent(db):
    await _write("plain", PLAIN, expose_joule=True, api_slug="joule-reach-p1")
    async with SessionLocal() as s:
        row = await get_agent_by_name(s, PREFIX + "plain")
    assert row is not None and row.expose_joule == 1


def _body(server: dict[str, Any], **patch: Any) -> dict[str, Any]:
    return {"name": PREFIX + "gate", "description": "d", "instructions": "i",
            "mcp_servers": [_copy(server)], "expose_chat": False,
            "api_slug": "joule-reach-g1", **patch}


@pytest.mark.parametrize("server,message", CASES)
def test_the_gate_refuses_joule(server, message):
    from agents.admin import AgentPayload

    with pytest.raises(ValidationError) as exc:
        AgentPayload(**_body(server, expose_joule=True))
    said = json.dumps(exc.value.errors(include_input=False, include_context=False,
                                       include_url=False))
    assert "expose_joule" in said
    assert message in said
    for value in VALUES:
        assert value not in said


@pytest.mark.parametrize("server,_message", CASES)
def test_the_gate_accepts_the_entry_without_joule(server, _message):
    from agents.admin import AgentPayload

    AgentPayload(**_body(server, expose_joule=False))
    AgentPayload(**_body(server))


def test_the_gate_accepts_a_plain_agent():
    from agents.admin import AgentPayload

    payload = AgentPayload(**_body(PLAIN, expose_joule=True))
    assert payload.expose_joule is True
