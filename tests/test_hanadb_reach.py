"""Task 20b: who can reach an agent with a ``builtin:hana`` entry.

The database user behind such an entry is a destination's technical user,
and on the first landscape it has wide privileges. The customer decided
(2026-11-10):

R1  An agent with a ``builtin:hana`` entry (with or without ``allow_select``)
    never lends its tools to personal agents: ``share_tools`` is false.
R2  An agent with a ``builtin:hana`` entry, with or without ``allow_select``
    (final review of Phases 2 and 3: the fixed checks return object source
    code, database users, grants and audit policies of the whole database):
    a. is not exposed to the invoke API;
    b. is chat-exposed only with tier ``advanced``;
    c. is nobody's peer (it may have peers of its own).
    The scheduler run endpoint and Run now stay allowed. ``allow_select``
    decides only whether ``run_select`` is registered (exactly ``true``,
    ``agents.hana.config.pins_of``).

Modelled on the approving ``builtin:bitbucket`` agent
(`tests/test_bitbucket_reach.py`): refused at the save gate, by storage (the
last gate: a script or a direct ``upsert_agent`` passes no payload) and, for a
row written by hand, closed again at registry build: such a row (a Phase 1
row that was valid before, basic chat without ``allow_select``, included)
still loads, and is built without the HANA tools, with one WARNING.

Run:  python -m pytest tests/test_hanadb_reach.py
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
from httpx import ASGITransport, AsyncClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

URL = "builtin:hana"
DEST = "HANA_PRD_SECRET_DEST"
READING = {"systems": [{"name": "prd", "destination": DEST}]}
SELECTING = {**READING, "allow_select": True}
# The reach rules do not depend on the switches: every rule holds alike.
WIDE = {**SELECTING, "allow_select_all": True}
BLOCKS = [READING, SELECTING, WIDE]
NOTES = {"url": "builtin:sapnotes", "auth_mode": "none"}
AGENTS = "/admin/api/agents"
# export_result is registered for every entry, like the three reading tools.
READ_TOOLS = {"list_systems", "list_checks", "run_check", "export_result"}

SHARE_RULE = "share_tools: an agent with a builtin:hana entry cannot share its tools"
# Since the connector library (2.66.0) sharing is an agent_tools connector,
# which refuses an agent with a builtin:hana entry.
CONNECTOR_RULE = "an agent offered as a connector may not hold a builtin:hana entry"
INVOKE_RULE = "expose_invoke: must be false for an agent with a builtin:hana entry"
CHAT_RULE = "tier: must be advanced for a chat-exposed agent with a builtin:hana entry"
PEER_RULE = "an agent with a builtin:hana entry may not be a peer"
NO_HANA_TOOLS = "is built without the HANA tools"


def entry(block: dict[str, Any], url: str = URL) -> dict[str, Any]:
    return {"url": url, "auth_mode": "destination", "oauth": json.loads(json.dumps(block))}


def body(name: str, *servers: dict, **patch: Any) -> dict[str, Any]:
    return {"name": name, "description": "d", "instructions": "i",
            "mcp_servers": list(servers), **patch}


def _said(exc: ValidationError) -> str:
    return json.dumps(exc.errors(include_input=False, include_context=False,
                                 include_url=False))


async def _wipe() -> None:
    from agents.db import (
        AgentConfig,
        ChatUserConnector,
        Connector,
        SessionLocal,
        SkillConfig,
        init_db,
    )

    await init_db()
    async with SessionLocal() as s:
        await s.execute(delete(ChatUserConnector))
        await s.execute(delete(Connector))
        await s.execute(delete(AgentConfig))
        await s.execute(delete(SkillConfig))
        await s.commit()


@pytest.fixture
async def client():
    import app as app_module

    await _wipe()
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c


async def _names() -> list[str]:
    from agents.db import SessionLocal, list_agents

    async with SessionLocal() as s:
        return sorted(r.name for r in await list_agents(s))


# --- the messages ---------------------------------------------------------------

def test_the_messages_name_the_entry_not_allow_select():
    from agents import db

    texts = (db.HANA_INVOKE_MESSAGE, db.HANA_CHAT_MESSAGE, db._HANA_PEER_RULE,
             db.HANA_SHARE_MESSAGE)
    for text in texts:
        assert "builtin:hana entry" in text
        assert "allow_select" not in text and "SELECT" not in text
    assert db.HANA_INVOKE_MESSAGE.startswith(INVOKE_RULE)
    assert db.HANA_CHAT_MESSAGE.startswith(CHAT_RULE)
    assert db._HANA_PEER_RULE.startswith(PEER_RULE)


# --- the payload gate --------------------------------------------------------------

@pytest.mark.parametrize("block", BLOCKS)
@pytest.mark.parametrize("url", [URL, "Builtin:HANA", " builtin:hana/ "])
def test_r1_the_gate_ignores_share_tools_for_any_hana_entry(block, url):
    """``share_tools`` is accepted and ignored since 2.66.0: what shares is an
    ``agent_tools`` connector, which refuses such an agent (below)."""
    from agents.admin import AgentPayload

    payload = AgentPayload.model_validate(body("dba", entry(block, url), expose_chat=False,
                                               share_tools=True))
    assert payload.share_tools_kwargs() == {}


@pytest.mark.parametrize("block", BLOCKS)
def test_r2a_the_gate_refuses_the_invoke_api_for_any_hana_entry(block):
    from agents.admin import AgentPayload

    with pytest.raises(ValidationError) as refused:
        AgentPayload.model_validate(body("dba", entry(block), expose_chat=False,
                                         expose_invoke=True, api_slug="dba"))
    said = _said(refused.value)
    assert INVOKE_RULE in said and DEST not in said


@pytest.mark.parametrize("block", [*BLOCKS, {**READING, "allow_select": False}])
@pytest.mark.parametrize("patch", [
    {}, {"expose_chat": True}, {"tier": "basic"}, {"expose_chat": True, "tier": "basic"},
])
def test_r2b_the_gate_refuses_basic_chat_for_any_hana_entry(block, patch):
    """Without the keys as well: ``expose_chat`` defaults to true, and an
    absent tier is not "advanced"."""
    from agents.admin import AgentPayload

    with pytest.raises(ValidationError) as refused:
        AgentPayload.model_validate(body("dba", entry(block), **patch))
    said = _said(refused.value)
    assert CHAT_RULE in said and DEST not in said


@pytest.mark.parametrize("block", BLOCKS)
@pytest.mark.parametrize("patch", [
    {"expose_chat": False},
    {"expose_chat": False, "tier": "basic"},
    {"expose_chat": True, "tier": "advanced"},
    {"expose_chat": False, "expose_api": True, "api_slug": "dba"},
    {"expose_chat": False, "share_tools": False},
])
def test_the_gate_accepts_what_the_rules_allow(block, patch):
    from agents.admin import AgentPayload

    AgentPayload.model_validate(body("dba", entry(block), **patch))


def test_the_seed_hana_monitor_still_passes():
    from agents.admin import AgentPayload

    seed = json.loads((ROOT / "agents.seed.json").read_text(encoding="utf-8"))
    (agent,) = [a for a in seed["agents"] if a["name"] == "hana-monitor"]
    AgentPayload.model_validate(agent)
    # And with Allow SELECT turned on by an admin: it is advanced.
    turned_on = json.loads(json.dumps(agent))
    (server,) = [s for s in turned_on["mcp_servers"] if s["url"] == URL]
    server["oauth"]["allow_select"] = True
    AgentPayload.model_validate(turned_on)


# --- the API -------------------------------------------------------------------

async def test_r1_the_api_never_shares_a_hana_agent(client):
    """The payload's ``share_tools`` is ignored; offering the agent as a
    connector is refused, and an offered agent cannot get a hana entry."""
    r = await client.post(AGENTS, json=body("dba", entry(READING), expose_chat=False,
                                            share_tools=True))
    assert r.status_code == 201 and r.json()["share_tools"] is False
    offer = {"slug": "dba", "type": "agent_tools", "name": "DBA", "description": "",
             "enabled": True, "audience": "everyone", "config": {"agent": "dba"}}
    r = await client.post("/admin/api/connectors", json=offer)
    assert r.status_code == 422 and CONNECTOR_RULE in r.text and DEST not in r.text
    r = await client.post(AGENTS, json=body("lender", NOTES, expose_chat=False))
    assert r.status_code == 201, r.text
    lender_id = r.json()["id"]
    r = await client.post("/admin/api/connectors", json={
        **offer, "slug": "lender", "config": {"agent": "lender"}})
    assert r.status_code == 201, r.text
    connector_id = r.json()["id"]
    r = await client.put(f"{AGENTS}/{lender_id}",
                         json=body("lender", NOTES, entry(READING), expose_chat=False))
    assert r.status_code == 422 and CONNECTOR_RULE in r.text and DEST not in r.text
    listed = {a["name"]: a for a in (await client.get(AGENTS)).json()}
    assert listed["dba"]["share_tools"] is False and listed["lender"]["share_tools"] is True
    assert len(listed["lender"]["mcp_servers"]) == 1
    assert (await client.delete(f"/admin/api/connectors/{connector_id}")).status_code == 204


@pytest.mark.parametrize("block", BLOCKS)
async def test_r2a_the_api_refuses_invoke_both_ways(client, block):
    r = await client.post(AGENTS, json=body("dba", entry(block), expose_chat=False,
                                            expose_invoke=True, api_slug="dba"))
    assert r.status_code == 422 and INVOKE_RULE in r.text and DEST not in r.text
    # An invoke agent that is given a hana entry.
    r = await client.post(AGENTS, json=body("dba", NOTES, expose_chat=False,
                                            expose_invoke=True, api_slug="dba"))
    assert r.status_code == 201, r.text
    r = await client.put(f"{AGENTS}/{r.json()['id']}",
                         json=body("dba", NOTES, entry(block), expose_chat=False,
                                   api_slug="dba"))
    assert r.status_code == 422 and INVOKE_RULE in r.text
    # A hana agent that is exposed to the invoke API.
    r = await client.post(AGENTS, json=body("sel", entry(block), expose_chat=False))
    assert r.status_code == 201, r.text
    r = await client.put(f"{AGENTS}/{r.json()['id']}",
                         json=body("sel", entry(block), expose_chat=False,
                                   expose_invoke=True, api_slug="sel"))
    assert r.status_code == 422 and INVOKE_RULE in r.text


@pytest.mark.parametrize("block", BLOCKS)
async def test_r2b_the_api_refuses_basic_chat_both_ways(client, block):
    r = await client.post(AGENTS, json=body("dba", entry(block), tier="basic"))
    assert r.status_code == 422 and CHAT_RULE in r.text and DEST not in r.text
    # A basic chat agent that is given a hana entry.
    r = await client.post(AGENTS, json=body("dba", NOTES, tier="basic"))
    assert r.status_code == 201, r.text
    dba_id = r.json()["id"]
    r = await client.put(f"{AGENTS}/{dba_id}",
                         json=body("dba", entry(block), tier="basic"))
    assert r.status_code == 422 and CHAT_RULE in r.text
    # ... fine once it is advanced, or off chat.
    r = await client.put(f"{AGENTS}/{dba_id}",
                         json=body("dba", entry(block), tier="advanced"))
    assert r.status_code == 200, r.text
    r = await client.put(f"{AGENTS}/{dba_id}",
                         json=body("dba", entry(block), tier="basic"))
    assert r.status_code == 422 and CHAT_RULE in r.text
    r = await client.post(AGENTS, json=body("sel", entry(block), expose_chat=False,
                                            tier="basic"))
    assert r.status_code == 201, r.text
    r = await client.put(f"{AGENTS}/{r.json()['id']}",
                         json=body("sel", entry(block), expose_chat=True,
                                   tier="basic"))
    assert r.status_code == 422 and CHAT_RULE in r.text


@pytest.mark.parametrize("block", BLOCKS)
async def test_scheduled_and_advanced_chat_hana_agents_are_stored(client, block):
    r = await client.post(AGENTS, json=body(
        "dba", entry(block), expose_chat=False, expose_api=True, api_slug="dba",
        run_prompt="Run the daily checks."))
    assert r.status_code == 201, r.text
    r = await client.post(AGENTS, json=body("chat-dba", entry(block), tier="advanced"))
    assert r.status_code == 201, r.text


@pytest.mark.parametrize("block", BLOCKS)
async def test_r2c_no_agent_may_name_a_hana_agent_as_a_peer(client, block):
    r = await client.post(AGENTS, json=body("dba", entry(block), expose_chat=False))
    assert r.status_code == 201, r.text
    r = await client.post(AGENTS, json=body("helper", NOTES, peers=["dba"]))
    assert r.status_code == 422 and PEER_RULE in r.text and "peers" in r.text
    assert DEST not in r.text
    assert await _names() == ["dba"]
    r = await client.post(AGENTS, json=body("helper", NOTES))
    assert r.status_code == 201, r.text
    helper_id = r.json()["id"]
    r = await client.put(f"{AGENTS}/{helper_id}", json=body("helper", NOTES, peers=["dba"]))
    assert r.status_code == 422 and PEER_RULE in r.text
    r = await client.put(f"{AGENTS}/{helper_id}", json=body("helper", NOTES, description="x"))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("helper_enabled", [True, False])
@pytest.mark.parametrize("block", BLOCKS)
async def test_r2c_an_agent_that_is_a_peer_cannot_be_given_a_hana_entry(
        client, helper_enabled, block):
    r = await client.post(AGENTS, json=body("dba", NOTES, expose_chat=False))
    assert r.status_code == 201, r.text
    dba_id = r.json()["id"]
    r = await client.post(AGENTS, json=body("helper", NOTES, peers=["dba"],
                                            enabled=helper_enabled))
    assert r.status_code == 201, r.text
    with_hana = body("dba", entry(block), expose_chat=False)
    for send in (client.put(f"{AGENTS}/{dba_id}", json=with_hana),
                 client.post(AGENTS, json=with_hana),
                 client.put(f"{AGENTS}/{dba_id}", json={**with_hana, "name": "dba2"})):
        r = await send
        assert r.status_code == 422, r.text
        assert PEER_RULE in r.text and "'helper'" in r.text and DEST not in r.text
    helper_id = [a for a in (await client.get(AGENTS)).json() if a["name"] == "helper"][0]["id"]
    r = await client.put(f"{AGENTS}/{helper_id}", json=body("helper", NOTES, peers=[]))
    assert r.status_code == 200, r.text
    r = await client.put(f"{AGENTS}/{dba_id}", json=with_hana)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("block", BLOCKS)
async def test_r2c_a_hana_agent_may_have_peers_of_its_own(client, block):
    r = await client.post(AGENTS, json=body("helper", NOTES))
    assert r.status_code == 201, r.text
    r = await client.post(AGENTS, json=body("dba", entry(block), expose_chat=False,
                                            peers=["helper"]))
    assert r.status_code == 201, r.text


async def test_a_phase_1_row_that_breaks_the_rules_still_loads_and_must_be_fixed(client):
    """A row stored before the rules covered every entry (basic chat, no
    allow_select) is listed as it is; its next save must comply."""
    from agents.db import AgentConfig, SessionLocal

    async with SessionLocal() as s:
        s.add(AgentConfig(name="dba", description="d", instructions="i",
                          mcp_url=URL, auth_mode="destination",
                          oauth_json=json.dumps(READING), enabled=1,
                          expose_chat=1, tier="basic"))
        await s.commit()
    r = await client.get(AGENTS)
    assert r.status_code == 200
    (row,) = r.json()
    assert row["name"] == "dba" and row["tier"] == "basic"
    r = await client.put(f"{AGENTS}/{row['id']}",
                         json=body("dba", entry(READING), description="x"))
    assert r.status_code == 422 and CHAT_RULE in r.text
    r = await client.put(f"{AGENTS}/{row['id']}",
                         json=body("dba", entry(READING), tier="advanced"))
    assert r.status_code == 200, r.text


# --- the import ----------------------------------------------------------------

@pytest.mark.parametrize("block", BLOCKS)
async def test_an_import_is_held_to_the_rules_whatever_the_order(client, block):
    dba = body("dba", entry(block), expose_chat=False)
    helper = body("helper", NOTES, peers=["dba"])
    for agents in ([dba, helper], [helper, dba]):
        r = await client.post("/admin/api/import", json={"agents": agents})
        assert r.status_code == 422, r.text
        assert PEER_RULE in r.text
        assert await _names() == []
    for bad, rule in ((body("dba", entry(block)), CHAT_RULE),
                      (body("dba", entry(block), expose_chat=False,
                            expose_invoke=True, api_slug="dba"), INVOKE_RULE)):
        r = await client.post("/admin/api/import", json={"agents": [bad]})
        assert r.status_code == 422 and rule in r.text, r.text
    r = await client.post("/admin/api/import", json={"agents": [dba, body("helper", NOTES)]})
    assert r.status_code == 200, r.text
    assert await _names() == ["dba", "helper"]
    # An old bundle's share_tools makes a connector that stays switched off.
    r = await client.post("/admin/api/import", json={"agents": [
        body("dba", entry(block), expose_chat=False, share_tools=True)]})
    assert r.status_code == 200, r.text
    assert any(CONNECTOR_RULE in w for w in r.json()["warnings"])
    listed = {a["name"]: a for a in (await client.get(AGENTS)).json()}
    assert listed["dba"]["share_tools"] is False


async def test_an_import_may_drop_the_peer_and_add_the_entry_in_one_bundle(client):
    r = await client.post("/admin/api/import", json={"agents": [
        body("dba", NOTES, expose_chat=False),
        body("helper", NOTES, peers=["dba"])]})
    assert r.status_code == 200, r.text
    dba = body("dba", entry(READING), expose_chat=False)
    r = await client.post("/admin/api/import", json={"agents": [dba, body("helper", NOTES)]})
    assert r.status_code == 422 and PEER_RULE in r.text
    for agents in ([dba, body("helper", NOTES, peers=[])],
                   [body("helper", NOTES, peers=[]), dba]):
        r = await client.post("/admin/api/import", json={"agents": agents})
        assert r.status_code == 200, r.text


# --- storage, reached without the payload ---------------------------------------

@pytest.mark.parametrize("block", BLOCKS)
async def test_a_direct_upsert_is_held_to_every_rule(block):
    from agents.db import SessionLocal, upsert_agent

    await _wipe()
    kw = {"description": "d", "instructions": "i"}
    async with SessionLocal() as s:
        with pytest.raises(ValueError, match="^tier: must be advanced"):
            await upsert_agent(s, name="dba", mcp_servers=[entry(block)], **kw)
        await s.rollback()
        with pytest.raises(ValueError, match="^share_tools: an agent with a builtin:hana"):
            await upsert_agent(s, name="dba", mcp_servers=[NOTES, entry(block)],
                               expose_chat=False, share_tools=True, **kw)
        await s.rollback()
        with pytest.raises(ValueError, match="^expose_invoke: must be false"):
            await upsert_agent(s, name="dba", mcp_servers=[entry(block)],
                               expose_chat=False, expose_invoke=True, api_slug="dba", **kw)
        await s.rollback()
    async with SessionLocal() as s:
        await upsert_agent(s, name="dba", mcp_servers=[entry(READING)], tier="advanced", **kw)
        await upsert_agent(s, name="reader", mcp_servers=[entry(READING)],
                           expose_chat=False, **kw)
        for peer in ("dba", "reader"):
            with pytest.raises(ValueError, match=PEER_RULE):
                await upsert_agent(s, name="helper", mcp_servers=[NOTES], peers=[peer], **kw)
            await s.rollback()
    assert await _names() == ["dba", "reader"]


async def test_a_kept_tier_is_the_stored_one():
    """An update that sends no tier keeps it, and the rule judges the kept one."""
    from agents.db import SessionLocal, upsert_agent

    await _wipe()
    kw = {"description": "d", "instructions": "i"}
    async with SessionLocal() as s:
        await upsert_agent(s, name="dba", mcp_servers=[NOTES], tier="advanced", **kw)
        await upsert_agent(s, name="dba", mcp_servers=[entry(READING)], **kw)
        await upsert_agent(s, name="dba", mcp_servers=[entry(SELECTING)], **kw)
        await upsert_agent(s, name="basic", mcp_servers=[NOTES], **kw)
        with pytest.raises(ValueError, match="^tier: must be advanced"):
            await upsert_agent(s, name="basic", mcp_servers=[entry(READING)], **kw)
        await s.rollback()


# --- the registry build: rows nobody checked ------------------------------------

async def _build(agents: list[dict[str, Any]], raw: dict[str, dict[str, Any]]):
    from pydantic_ai.models.test import TestModel

    from agents import registry as registry_module
    from agents.db import AgentConfig, SessionLocal, upsert_agent

    await _wipe()
    async with SessionLocal() as s:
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


async def _tool_names(agent) -> set[str]:
    from pydantic_ai import RunContext
    from pydantic_ai.models.test import TestModel
    from pydantic_ai.usage import RunUsage

    from agents.ide.readonly import ReadOnlyGuard

    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    names: set[str] = set()
    for toolset in getattr(agent, "_user_toolsets", ()) or ():
        if isinstance(toolset, ReadOnlyGuard):
            names |= set(await toolset.get_tools(ctx))
    return names


def _delegations(agent) -> set[str]:
    names = set(agent._function_toolset.tools)
    return {n.removeprefix("delegate_") for n in names if n.startswith("delegate_")}


def _agent(name: str, *servers: dict, **patch: Any) -> dict[str, Any]:
    return {"name": name, "description": "d", "instructions": "i",
            "mcp_servers": list(servers), **patch}


def _warnings(caplog) -> str:
    return "\n".join(caplog.handler.format(r) for r in caplog.records
                     if r.name == "agents.registry" and r.levelno == logging.WARNING)


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_a_build_gives_no_hana_tools_to_a_row_that_breaks_r2a_or_r2b(caplog):
    """A Phase 1 row that was valid before (basic chat, no allow_select)
    included: it loads, the build goes on, the row has no HANA tools."""
    caplog.set_level(logging.INFO)
    build = await _build(
        [_agent("basic_chat", entry(READING), NOTES, expose_chat=False),
         _agent("basic_select", entry(SELECTING), NOTES, expose_chat=False),
         _agent("invoked", entry(READING), NOTES, expose_chat=False),
         _agent("invoked_select", entry(SELECTING), NOTES, expose_chat=False),
         _agent("advanced_chat", entry(SELECTING), tier="advanced"),
         _agent("advanced_reader", entry(READING), tier="advanced"),
         _agent("scheduled", entry(READING), expose_chat=False, expose_api=True,
                api_slug="scheduled")],
        raw={"basic_chat": {"expose_chat": 1},
             "basic_select": {"expose_chat": 1},
             "invoked": {"expose_invoke": 1, "api_slug": "invoked"},
             "invoked_select": {"expose_invoke": 1, "api_slug": "invoked_select"}})
    for name in ("basic_chat", "basic_select", "invoked", "invoked_select"):
        names = await _tool_names(build.specialists[name])
        assert names, name  # its other server is built
        assert not any("hana" in n or n in READ_TOOLS | {"run_select"} for n in names), name
    assert await _tool_names(build.specialists["advanced_chat"]) == READ_TOOLS | {"run_select"}
    assert await _tool_names(build.specialists["advanced_reader"]) == READ_TOOLS
    assert await _tool_names(build.specialists["scheduled"]) == READ_TOOLS
    said = _warnings(caplog)
    assert said.count(NO_HANA_TOOLS) == 4
    for name in ("basic_chat", "basic_select", "invoked", "invoked_select"):
        assert f"'{name}'" in said
    assert DEST not in said and "prd" not in said


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_a_build_gives_no_hana_tools_to_a_hand_written_true_on_basic_chat(caplog):
    caplog.set_level(logging.INFO)
    build = await _build(
        [_agent("dba", entry(READING), NOTES, expose_chat=False)],
        raw={"dba": {"expose_chat": 1,
                     "oauth_json": json.dumps({**READING, "allow_select": "true"})}})
    names = await _tool_names(build.specialists["dba"])
    assert names and not any("hana" in n or n in READ_TOOLS | {"run_select"} for n in names)
    assert NO_HANA_TOOLS in _warnings(caplog)


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_a_row_with_two_hana_entries_on_basic_chat_gets_one_warning(caplog):
    """Withheld for two reasons, said once: the HANA tools are already gone."""
    caplog.set_level(logging.INFO)
    build = await _build(
        [_agent("dba", NOTES, expose_chat=False)],
        raw={"dba": {"expose_chat": 1, "extra_servers_json": json.dumps(
            [entry(READING), entry(SELECTING)])}})
    names = await _tool_names(build.specialists["dba"])
    assert names and not any("hana" in n or n in READ_TOOLS | {"run_select"} for n in names)
    said = _warnings(caplog)
    assert said.count("built without the HANA tools") == 1
    assert "more than one builtin:hana entry" in said


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_a_build_shares_nothing_of_a_row_with_a_hana_entry(caplog):
    caplog.set_level(logging.INFO)
    build = await _build(
        [_agent("dba", entry(READING), NOTES, expose_chat=False),
         _agent("lender", NOTES, share_tools=True)],
        raw={"dba": {"share_tools": 1}})
    assert "dba" in build.specialists
    assert "dba" not in build.shared_toolsets and "lender" in build.shared_toolsets
    said = _warnings(caplog)
    assert said.count("shares nothing with personal agents") == 1
    assert "'dba'" in said and DEST not in said


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_a_build_attaches_no_delegation_tool_to_any_hana_agent(caplog):
    caplog.set_level(logging.INFO)
    build = await _build(
        [_agent("dba", entry(SELECTING), expose_chat=False),
         _agent("reader", entry(READING), expose_chat=False),
         _agent("notes", NOTES, expose_chat=False),
         _agent("helper", NOTES)],
        raw={"helper": {"peers_json": json.dumps(["dba", "reader", "notes"])}})
    assert _delegations(build.specialists["helper"]) == {"notes"}
    assert not {"dba", "reader"} & _delegations(build.orchestrator)
    # The hana agents themselves are built whole: the scheduler runs them.
    assert await _tool_names(build.specialists["dba"]) == READ_TOOLS | {"run_select"}
    assert await _tool_names(build.specialists["reader"]) == READ_TOOLS
    said = _warnings(caplog)
    assert said.count("no delegation tool is attached") == 2
    assert "'helper'" in said and "'dba'" in said and "'reader'" in said
    assert DEST not in said


# --- the invoke API: the last line ---------------------------------------------

@pytest.mark.parametrize("block", BLOCKS)
async def test_a_hand_written_hana_row_is_404_at_the_invoke_route(block):
    from fastapi import FastAPI

    from agents import invoke
    from agents.auth import current_jwt, current_principal
    from agents.db import AgentConfig, SessionLocal

    await _wipe()
    async with SessionLocal() as s:
        s.add(AgentConfig(name="dba", description="d", instructions="i",
                          mcp_url=URL, auth_mode="destination",
                          oauth_json=json.dumps(block), enabled=1,
                          expose_chat=0, expose_invoke=1, api_slug="dba"))
        await s.commit()
    inner = FastAPI()
    inner.include_router(invoke.router)

    async def app(scope, receive, send):
        # The real app's middleware binds these from the validated JWT.
        p = current_principal.set("alice@example.com")
        j = current_jwt.set("jwt-of-alice")
        try:
            await inner(scope, receive, send)
        finally:
            current_principal.reset(p)
            current_jwt.reset(j)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/invoke/dba", files={"input": (None, "hello")})
    assert r.status_code == 404 and r.json() == {"detail": "No such agent"}


async def test_the_reach_rules_hold_with_allow_select_all(client):
    """The switch that opens free SELECT changes no reach rule: invoke, basic
    chat, a peer and sharing are refused exactly as for an entry without it,
    and the entry that is accepted is stored with the switch."""
    from agents.admin import AgentPayload

    for patch, rule in (({"expose_invoke": True, "api_slug": "dba", "expose_chat": False},
                         INVOKE_RULE),
                        ({"tier": "basic"}, CHAT_RULE)):
        refusals = []
        for block in (SELECTING, WIDE):
            with pytest.raises(ValidationError) as refused:
                AgentPayload.model_validate(body("dba", entry(block), **patch))
            refusals.append(_said(refused.value))
        assert rule in refusals[0] and refusals[0] == refusals[1]
    r = await client.post(AGENTS, json=body("dba", entry(WIDE), expose_chat=False))
    assert r.status_code == 201, r.text
    listed = {a["name"]: a for a in (await client.get(AGENTS)).json()}
    (hana,) = [s for s in listed["dba"]["mcp_servers"] if s["url"] == URL]
    assert hana["oauth"]["allow_select_all"] is True
    r = await client.post(AGENTS, json=body("helper", NOTES, peers=["dba"]))
    assert r.status_code == 422 and PEER_RULE in r.text and DEST not in r.text
