"""The registry build decides which agents are offered to SAP Joule.

``BuildResult.joule_agents`` (slug -> agent name) is the only list the
per-agent A2A route and the Joule MCP server read. The save gate and storage
refuse ``expose_joule`` for an approving ``builtin:bitbucket`` entry and for
a ``builtin:hana`` entry and require an ``api_slug``; a row written by hand
passes neither, so the build closes it again, with one WARNING naming the
agent and the rule, never a system, destination or workspace.
"""
from __future__ import annotations

import json
import logging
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
from sqlalchemy import delete, select  # noqa: E402

NOTES = {"url": "builtin:sapnotes", "auth_mode": "none"}
BB_DEST = "BB_SECRET_DEST"
BB_WS = "secret-ws"
APPROVING = {"destination": BB_DEST, "workspace": BB_WS,
             "allow_comment": True, "allow_approve": True}
HANA_DEST = "HANA_SECRET_DEST"
HANA = {"systems": [{"name": "sysx", "destination": HANA_DEST}]}

REACH_RULE = ("is exposed to SAP Joule but its builtin:bitbucket entry approves or it "
              "has a builtin:hana entry; it is not offered to Joule")
NO_SLUG_RULE = "is exposed to SAP Joule but has no api_slug; it is not offered to Joule"


def _entry(url: str, block: dict[str, Any]) -> dict[str, Any]:
    return {"url": url, "auth_mode": "destination", "oauth": json.loads(json.dumps(block))}


def _agent(name: str, *servers: dict, **patch: Any) -> dict[str, Any]:
    return {"name": name, "description": "d", "instructions": "i",
            "mcp_servers": list(servers), **patch}


async def _build(agents: list[dict[str, Any]], raw: dict[str, dict[str, Any]]):
    from pydantic_ai.models.test import TestModel

    from agents import registry as registry_module
    from agents.db import AgentConfig, SessionLocal, SkillConfig, init_db, upsert_agent

    await init_db()
    async with SessionLocal() as s:
        await s.execute(delete(AgentConfig))
        await s.execute(delete(SkillConfig))
        await s.commit()
        for agent in agents:
            await upsert_agent(s, **agent)
        await s.commit()
        for name, columns in raw.items():
            row = (await s.execute(
                select(AgentConfig).where(AgentConfig.name == name))).scalar_one()
            for column, value in columns.items():
                setattr(row, column, value)
        await s.commit()
    real_get_model = registry_module.get_model
    registry_module.get_model = lambda *a, **k: TestModel()
    try:
        return await registry_module.build_orchestrator()
    finally:
        registry_module.get_model = real_get_model


def _warnings(caplog) -> str:
    return "\n".join(caplog.handler.format(r) for r in caplog.records
                     if r.name == "agents.registry" and r.levelno == logging.WARNING)


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_only_enabled_exposed_rows_with_a_slug_are_offered(caplog):
    caplog.set_level(logging.INFO)
    build = await _build(
        [_agent("Alpha agent", NOTES, expose_joule=True, api_slug="alpha"),
         _agent("plain", NOTES, api_slug="plain"),
         _agent("off", NOTES, expose_joule=True, api_slug="off", enabled=False),
         _agent("slugless", NOTES, expose_chat=False),
         _agent("unbuilt", NOTES, expose_joule=True, api_slug="unbuilt")],
        # A hand-written SharePoint entry without its pins is refused at
        # build: the row has no usable server, so its specialist is not built.
        raw={"slugless": {"expose_joule": 1},
             "unbuilt": {"mcp_url": "builtin:sharepoint", "auth_mode": "destination",
                         "oauth_json": "{}"}})
    assert "Alpha agent" in build.specialists
    assert "unbuilt" not in build.specialists
    assert build.joule_agents == {"alpha": "Alpha agent"}
    said = _warnings(caplog)
    assert REACH_RULE not in said
    assert said.count(NO_SLUG_RULE) == 1 and "'slugless'" in said


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_a_hand_written_row_that_breaks_a_reach_rule_is_not_offered(caplog):
    caplog.set_level(logging.INFO)
    build = await _build(
        [_agent("reviewer", _entry("builtin:bitbucket", APPROVING), NOTES,
                expose_chat=False, expose_api=True, api_slug="reviewer"),
         _agent("dba", _entry("builtin:hana", HANA), NOTES, expose_chat=False,
                api_slug="dba"),
         _agent("fine", NOTES, expose_joule=True, api_slug="fine")],
        raw={"reviewer": {"expose_joule": 1}, "dba": {"expose_joule": 1}})
    assert "reviewer" in build.specialists and "dba" in build.specialists
    assert build.joule_agents == {"fine": "fine"}
    said = _warnings(caplog)
    assert said.count(REACH_RULE) == 2
    assert f"Agent 'reviewer' {REACH_RULE}" in said
    assert f"Agent 'dba' {REACH_RULE}" in said
    for value in (BB_DEST, BB_WS, HANA_DEST, "sysx"):
        assert value not in said


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_an_empty_build_offers_nothing():
    build = await _build([], raw={})
    assert build.joule_agents == {}
