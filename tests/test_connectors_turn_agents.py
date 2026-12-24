"""The connectors of a web chat turn and agents: ``agent_tools`` entries
(lent, judged again at the turn, no sign-in of their own), a deep personal
agent's sub-agents, delegated and consulted agents, and the old ``tools`` key
of personal agents, which connectors replace (never read). Harness:
``tests/connectors_turn_helpers.py``.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_turn_agents.py -q
"""

# The fixtures are imported by name and taken as parameters by the tests.
# ruff: noqa: F811

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402
from pydantic_ai.toolsets import FunctionToolset  # noqa: E402

from agents.auth import current_principal  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.db import AgentConfig, ChatUserAgent, SessionLocal  # noqa: E402
from agents.oauth2 import OAuthAuthorizationRequired  # noqa: E402
from agents.webchat import run  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402
from tests.connectors_turn_helpers import (  # noqa: E402,F401
    ALICE,
    API,
    TOOLS,
    DeepScript,
    Script,
    _clean,
    _helper_entry,
    _lend,
    _personal,
    _specialist,
    _tools_agent,
    client,
    connect,
    kind,
    orchestrator,
    turn,
)


# ---------------------------------------------------------------------------
# agent_tools entries
# ---------------------------------------------------------------------------
async def test_an_agent_tools_entry_lends_the_builds_tool_sets(client, monkeypatch):
    await _tools_agent("helper")
    row = await h.make_connector({"slug": "helper_tools", "type": "agent_tools",
                                  "name": "Helper tools", "description": "",
                                  "enabled": True, "audience": "everyone",
                                  "config": {"agent": "helper"}})
    await h.enable_for(ALICE, row.id)
    script = Script(("helper_tools_lookup", {}))
    _lend(monkeypatch, script, "helper")
    _, events = await turn(client)
    assert "helper_tools_lookup" in script.tools[0]
    assert events[-1][1]["status"] == "done"
    assert "[tools of an admin agent]" in (script.instructions[0] or "")
    # The build no longer holds the agent's servers: not attached, named in the note.
    run.registry.build.shared_toolsets = {}
    script2 = Script()
    orchestrator(monkeypatch, script2)
    _, events = await turn(client)
    assert "helper_tools_lookup" not in script2.tools[0]
    assert ("message", {"text": "Not available in this answer: Helper tools (not available)."}) \
        in events


async def test_an_agent_tools_entry_never_offers_a_sign_in_it_does_not_have(
        client, monkeypatch):
    row = await _helper_entry()

    def lookup() -> str:
        """A tool of the admin agent whose own server needs a sign-in."""
        raise OAuthAuthorizationRequired("mcp:helper")

    script = Script(("helper_tools_lookup", {}))
    orchestrator(monkeypatch, script)
    run.registry.build.shared_toolsets = {"helper": [FunctionToolset([lookup])]}
    _, events = await turn(client)
    assert row.slug == "helper_tools"
    assert events[-1][1]["status"] == "done"
    [returned] = [p for p in script.messages[-1][-1].parts if isinstance(p, ToolReturnPart)]
    assert returned.content == ct.AGENT_SIGN_IN_UNAVAILABLE
    assert not [d for e, d in events if e == "connector"]


@pytest.mark.parametrize("change", ["disabled", "sends", "advanced", "not_built"])
async def test_an_agent_tools_entry_is_judged_again_at_the_turn(monkeypatch, change):
    await _helper_entry()
    async with SessionLocal() as s:
        agent = (await s.execute(select(AgentConfig).where(
            AgentConfig.name == "helper"))).scalar_one()
        if change == "disabled":
            agent.enabled = 0
        elif change == "sends":
            agent.mcp_url, agent.auth_mode = "builtin:outlook", "oauth2"
            agent.oauth_json = json.dumps({"allow_send": True})
        elif change == "advanced":
            agent.tier = "advanced"
        await s.commit()
    shared = {} if change == "not_built" else {"helper": [FunctionToolset()]}
    build = SimpleNamespace(specialists={}, in_flight=None, shared_toolsets=shared)
    async with SessionLocal() as s:
        [entry] = await ct.entries_for(s, principal=ALICE, owner=ALICE, access="basic",
                                       chosen=None, build=build)
    assert entry.status == "unavailable" and not entry.usable
    # Unchanged, the same entry lends.
    if change == "not_built":
        build.shared_toolsets = {"helper": [FunctionToolset()]}
        async with SessionLocal() as s:
            [entry] = await ct.entries_for(s, principal=ALICE, owner=ALICE, access="basic",
                                           chosen=None, build=build)
        assert entry.usable


# ---------------------------------------------------------------------------
# Deep personal agents, delegated and consulted agents
# ---------------------------------------------------------------------------
async def test_a_deep_personal_agents_sub_agents_get_agent_tools_entries_only(
        client, monkeypatch, kind):
    mail = await h.make_connector()
    await connect(ALICE, mail)
    await _helper_entry()
    script = DeepScript()
    _lend(monkeypatch, Script(), "helper")
    # A personal agent without a model of its own runs on the orchestrator's.
    run.registry.orchestrator = Agent(FunctionModel(stream_function=script.stream,
                                                    model_name="m"))
    agent_id = await _personal(deep=1)
    _, events = await turn(client, agent_ref=f"mine:{agent_id}", access="advanced")
    assert events[-1][1]["status"] == "done"
    # The answering agent has both; its sub-agent only the lent tools, by
    # the same prefix: mail acts as the person and stays with the parent.
    assert {"helper_tools_lookup", *TOOLS} <= script.parent[0]
    assert script.child, "the sub-agent never ran"
    assert "helper_tools_lookup" in script.child[0]
    assert not (TOOLS & script.child[0])


async def test_a_sub_agent_gets_no_connector_without_an_agent_tools_entry(
        client, monkeypatch, kind):
    mail = await h.make_connector()
    await connect(ALICE, mail)
    script = DeepScript()
    _lend(monkeypatch, Script(), "helper")
    run.registry.orchestrator = Agent(FunctionModel(stream_function=script.stream,
                                                    model_name="m"))
    agent_id = await _personal(deep=1)
    await turn(client, agent_ref=f"mine:{agent_id}", access="advanced")
    assert TOOLS <= script.parent[0]
    assert script.child and not (TOOLS & script.child[0])
    assert not any(n.startswith("helper_tools_") for n in script.child[0])


async def test_a_delegated_specialist_gets_no_connector_tools(client, monkeypatch, kind):
    from agents.db import delegation_tool_name
    from agents.registry import _attach_delegation_tool

    await connect(ALICE, await h.make_connector())
    seen: list[set[str]] = []
    script = Script((delegation_tool_name("spec"), {"query": "Look."}))
    orchestrator(monkeypatch, script)
    _attach_delegation_tool(run.registry.orchestrator, _specialist(seen),
                            AgentConfig(name="spec", description="d", instructions="x",
                                        mcp_url="", auth_mode="none"))
    _, events = await turn(client)
    assert events[-1][1]["status"] == "done"
    assert TOOLS <= script.tools[0]
    assert seen and not (TOOLS & seen[0])


async def test_a_consulted_agent_gets_no_connector_tools(client, monkeypatch, kind):
    from agents.db import delegation_tool_name

    await connect(ALICE, await h.make_connector())
    async with SessionLocal() as s:
        s.add(AgentConfig(name="spec", description="d", instructions="x",
                          mcp_url="https://mcp.example.com/mcp", auth_mode="jwt",
                          enabled=1, expose_chat=1))
        await s.commit()
    seen: list[set[str]] = []
    script = Script((delegation_tool_name("spec"), {"query": "Look."}))
    orchestrator(monkeypatch, script)
    run.registry.build.specialists = {"spec": _specialist(seen)}
    agent_id = await _personal(consults_json=json.dumps(["spec"]))
    _, events = await turn(client, agent_ref=f"mine:{agent_id}")
    assert events[-1][1]["status"] == "done"
    assert TOOLS <= script.tools[0]
    assert seen and not (TOOLS & seen[0])


# ---------------------------------------------------------------------------
# The old ``tools`` key of a personal agent: never read (connectors replace it)
# ---------------------------------------------------------------------------
async def test_an_old_tool_source_is_reached_only_through_an_entry(client, monkeypatch):
    await _helper_entry()
    script = Script()
    _lend(monkeypatch, script, "helper")
    agent_id = await _personal(tools_json=json.dumps(["helper"]))
    _, events = await turn(client, agent_ref=f"mine:{agent_id}")
    assert events[-1][1]["status"] == "done"
    assert "helper_tools_lookup" in script.tools[0]
    assert "lookup" not in script.tools[0]
    assert not any(e == "message" and "tool source" in d.get("text", "") for e, d in events)


async def test_an_old_tool_source_without_an_entry_gives_nothing(client, monkeypatch):
    await _helper_entry(enabled_for=None)
    script = Script()
    _lend(monkeypatch, script, "helper")
    agent_id = await _personal(tools_json=json.dumps(["helper"]))
    _, events = await turn(client, agent_ref=f"mine:{agent_id}")
    assert events[-1][1]["status"] == "done"
    assert "lookup" not in script.tools[0]
    assert "helper_tools_lookup" not in script.tools[0]
    assert not any(e == "message" and "tool source" in d.get("text", "") for e, d in events)


async def test_a_basic_user_cannot_reach_an_advanced_audience_entry_through_tools(
        client, monkeypatch):
    # A basic-tier agent offered to advanced users only; the mirror says it shares.
    await _tools_agent("helper")
    await h.make_connector({"slug": "helper_tools", "type": "agent_tools",
                            "name": "Helper tools", "description": "", "enabled": True,
                            "audience": "advanced", "config": {"agent": "helper"}})
    r = await client.post(f"{API}/my/agents", json={"name": "Mine", "instructions": "Help.",
                                                    "tools": ["helper"]})
    assert r.status_code == 201, r.text
    assert (r.json()["tools"], r.json()["connectors"]) == ([], None)
    async with SessionLocal() as s:
        assert (await s.get(ChatUserAgent, r.json()["id"])).tools_json is None
    script = Script()
    _lend(monkeypatch, script, "helper")
    _, events = await turn(client, agent_ref=f"mine:{r.json()['id']}")
    assert events[-1][1]["status"] == "done"
    assert not any(n == "lookup" or n.endswith("_lookup") for n in script.tools[0])


async def test_a_routines_personal_agent_turn_gets_no_shared_tools(monkeypatch):
    from agents.access import current_access
    from agents.webchat import routine_runner

    await _helper_entry()
    script = Script()
    _lend(monkeypatch, script, "helper")
    agent_id = await _personal(tools_json=json.dumps(["helper"]))
    outcome = routine_runner._Outcome()
    p, a = current_principal.set(ALICE), current_access.set("basic")
    try:
        await routine_runner._run_turn(ALICE, "Daily", "Hello", f"mine:{agent_id}", outcome)
    finally:
        current_access.reset(a)
        current_principal.reset(p)
    assert outcome.status == "completed", outcome
    assert script.tools and not any(n.endswith("lookup") for n in script.tools[0])


async def test_with_connectors_switched_off_the_old_tools_give_nothing(client, monkeypatch):
    monkeypatch.setenv("CHAT_CONNECTORS", "0")
    await _helper_entry()
    script = Script()
    _lend(monkeypatch, script, "helper")
    agent_id = await _personal(tools_json=json.dumps(["helper"]))
    _, events = await turn(client, agent_ref=f"mine:{agent_id}")
    assert events[-1][1]["status"] == "done"
    assert not any(n.endswith("lookup") for n in script.tools[0])
