"""The old ``tools`` of personal agents (web chat addendum (g)), replaced by the
connector library: a personal agent's tools come only from the turn's
connectors (``agents/connectors/turn.py``).

Checked here: create, update and import accept ``tools`` and store nothing
(an import reports the named sources under ``dropped``); the export, the
agent answers and the catalogue's ``tool_sources`` answer none; the context
view lists none; a stored ``tools_json`` of an old row is never attached; and
the build still keeps the shared tool sets (the ``agent_tools`` connectors
lend them).

Run:  .venv/bin/python -m pytest tests/test_webchat_tools.py -q
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ.pop("MCP_URL_ALLOWLIST", None)

from pydantic_ai import Agent, FunctionToolset  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402

from agents import auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConversation,
    ChatFile,
    ChatMessage,
    ChatUserAgent,
    ChatUserSkill,
    SessionLocal,
    SkillConfig,
    init_db,
)
from agents.registry import RunCounter  # noqa: E402
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import my_routes, my_store, routes, run, user_agents  # noqa: E402

ALICE = "alice@example.com"
API = "/chat/api"
SECRET = "Zq7SecretMarker"


class FakeValidator:
    """``has_scope`` as ``XsuaaValidator`` answers it."""

    xsappname = "app!t1"

    def has_scope(self, payload, scope):
        return f"{self.xsappname}.{scope}" in (payload.get("scope") or [])


ROLES = {
    "user": {"user_name": "u", "scope": ["app!t1.user"]},
    "developer": {"user_name": "d", "scope": ["app!t1.user", "app!t1.developer"]},
}


def role_app() -> Any:
    """The web chat routers with the principal, a JWT and the claims of the
    role in ``x-test-role`` bound per request."""
    inner = FastAPI()
    inner.include_router(routes.router)
    inner.include_router(my_routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        role = dict(scope["headers"]).get(b"x-test-role", b"user").decode()
        p = current_principal.set(ALICE)
        j = current_jwt.set("jwt-of-alice")
        c = auth.current_claims.set(ROLES[role])
        try:
            await inner(scope, receive, send)
        finally:
            auth.current_claims.reset(c)
            current_principal.reset(p)
            current_jwt.reset(j)

    return asgi


def as_role(role: str) -> dict[str, dict[str, str]]:
    return {"headers": {"x-test-role": role}}


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatFile, ChatMessage, ChatConversation, ChatUserAgent, ChatUserSkill,
                      AgentConfig, SkillConfig):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = FakeValidator(), True
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a,model-b")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run, "HEARTBEAT_QUIET_SECONDS", 3600.0)
    await init_db()
    await wipe()
    yield
    await run.cancel_all_chat_runs()
    run._turns.clear()
    await wipe()
    auth._validator, auth._validator_checked = saved


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=role_app()),
                           base_url="http://test") as c:
        yield c


async def admin_agent(name: str, *, share: bool = True, enabled: bool = True,
                      tier: str = "basic", chat: bool = False,
                      mcp_url: str = "https://mcp.example.com/mcp",
                      extra: list[dict[str, Any]] | None = None) -> None:
    async with SessionLocal() as s:
        s.add(AgentConfig(
            name=name, description=f"The {name} agent.", instructions="x",
            mcp_url=mcp_url, auth_mode="jwt", enabled=1 if enabled else 0,
            expose_chat=1 if chat else 0, share_tools=1 if share else 0, tier=tier,
            extra_servers_json=json.dumps(extra) if extra else None))
        await s.commit()


async def set_admin(name: str, **values) -> None:
    async with SessionLocal() as s:
        row = (await s.execute(select(AgentConfig).where(AgentConfig.name == name))).scalar_one()
        for key, value in values.items():
            setattr(row, key, value)
        await s.commit()


def body(name: str = "Helper", **extra: Any) -> dict[str, Any]:
    return {"name": name, "instructions": "Help.", **extra}


def refusal(r) -> list[tuple[list, str]]:
    assert r.status_code == 422, r.text
    return [(d["loc"], d["msg"]) for d in r.json()["detail"]]


APPROVING = [{"url": "builtin:bitbucket", "auth_mode": "destination", "oauth": {
    "destination": "BITBUCKET", "workspace": "acme-ws",
    "allow_comment": True, "allow_approve": True}}]


# ---------------------------------------------------------------------------
# Save time: ``tools`` is accepted and ignored (POST, PUT)
# ---------------------------------------------------------------------------
async def stored_tools(aid: str) -> str | None:
    async with SessionLocal() as s:
        return (await s.get(ChatUserAgent, aid)).tools_json


@pytest.mark.parametrize("tools", [["jira-tools"], ["unknown"], [f"src-{i}" for i in range(6)],
                                   ["abap-tools"], [3], "jira-tools", None])
async def test_post_accepts_tools_and_stores_nothing(client, tools):
    await admin_agent("jira-tools")
    await admin_agent("abap-tools", tier="advanced")
    r = await client.post(f"{API}/my/agents", json=body(tools=tools), **as_role("user"))
    assert r.status_code == 201, r.text
    made = r.json()
    assert (made["tools"], made["tier"]) == ([], "basic")
    assert await stored_tools(made["id"]) is None
    listed = (await client.get(f"{API}/my/agents")).json()
    assert listed[0]["tools"] == []
    assert (await client.get(f"{API}/my/agents/{made['id']}")).json()["tools"] == []


async def test_put_accepts_tools_and_clears_what_an_old_row_held(client):
    await admin_agent("src")
    made = (await client.post(f"{API}/my/agents", json=body())).json()
    async with SessionLocal() as s:
        row = await s.get(ChatUserAgent, made["id"])
        row.tools_json = json.dumps(["src"])
        await s.commit()
    assert (await client.get(f"{API}/my/agents/{made['id']}")).json()["tools"] == []
    r = await client.put(f"{API}/my/agents/{made['id']}", json=body(tools=["src", "other"]))
    assert r.status_code == 200, r.text
    assert r.json()["tools"] == [] and await stored_tools(made["id"]) is None


async def test_an_old_advanced_source_no_longer_makes_the_agent_advanced(client):
    await admin_agent("abap-tools", tier="advanced")
    made = (await client.post(f"{API}/my/agents", json=body())).json()
    async with SessionLocal() as s:
        row = await s.get(ChatUserAgent, made["id"])
        row.tools_json = json.dumps(["abap-tools"])
        await s.commit()
    assert (await client.get(f"{API}/my/agents/{made['id']}")).json()["tier"] == "basic"
    r = await client.post(f"{API}/conversations", json={"agent_ref": made["ref"]})
    assert r.status_code == 201, r.text


# ---------------------------------------------------------------------------
# Import and export
# ---------------------------------------------------------------------------
def bundle(*agents: dict[str, Any]) -> dict[str, Any]:
    return {"format": "webchat-bundle/1", "agents": list(agents), "skills": []}


async def test_import_reports_every_named_source_under_dropped(client):
    await admin_agent("src")
    await admin_agent("abap-tools", tier="advanced")
    r = await client.post(f"{API}/my/import", json=bundle(
        body("A", tools=["src", "gone", "src", "abap-tools"]), body("B"),
        body("C", tools=[f"x{i}" for i in range(6)])), **as_role("developer"))
    assert r.status_code == 200, r.text
    report = r.json()
    assert report["agents"]["created"] == 3 and report["errors"] == []
    rule = my_store.TOOLS_REPLACED
    assert report["dropped"] == [
        {"item": "agent:A", "field": "tools", "name": n, "rule": rule}
        for n in ("src", "gone", "abap-tools")
    ] + [{"item": "agent:C", "field": "tools", "name": f"x{i}", "rule": rule}
         for i in range(6)]
    agents = (await client.get(f"{API}/my/agents", **as_role("developer"))).json()
    assert [(a["name"], a["tools"], a["tier"]) for a in agents] == [
        ("A", [], "basic"), ("B", [], "basic"), ("C", [], "basic")]
    for agent in agents:
        assert await stored_tools(agent["id"]) is None


async def test_import_reports_no_value_that_is_no_name(client):
    secret = f"<script>{SECRET}"
    r = await client.post(f"{API}/my/import", json=bundle(
        body("A", tools=[secret, 7, {"x": SECRET}]), body("B", tools=SECRET)))
    assert r.status_code == 200, r.text
    assert r.json()["agents"]["created"] == 2 and SECRET not in r.text
    assert r.json()["dropped"] == [
        {"item": "agent:A", "field": "tools", "name": None, "rule": my_store.TOOLS_REPLACED},
        {"item": "agent:B", "field": "tools", "name": None, "rule": my_store.TOOLS_REPLACED}]


async def test_export_carries_no_tools(client):
    await admin_agent("src")
    made = (await client.post(f"{API}/my/agents", json=body())).json()
    async with SessionLocal() as s:
        row = await s.get(ChatUserAgent, made["id"])
        row.tools_json = json.dumps(["src"])
        await s.commit()
    r = await client.get(f"{API}/my/export")
    assert json.loads(r.content)["agents"][0]["tools"] == []


# ---------------------------------------------------------------------------
# Catalogue and context
# ---------------------------------------------------------------------------
async def test_the_catalogue_answers_no_tool_sources(client):
    await admin_agent("jira-tools", mcp_url=f"https://user:{SECRET}@mcp.example.com/sse?t={SECRET}")
    await admin_agent("abap-tools", tier="advanced", mcp_url="https://arc1.example.org/mcp")
    await admin_agent("quiet", share=False, chat=True)
    for role, query in (("user", ""), ("developer", "?access=advanced")):
        r = await client.get(f"{API}/catalog{query}", **as_role(role))
        assert r.status_code == 200 and SECRET not in r.text
        assert r.json()["tool_sources"] == []
    agents = (await client.get(f"{API}/catalog", **as_role("user"))).json()["agents"]
    assert [a["name"] for a in agents] == ["quiet"]


async def test_the_context_lists_no_old_tool_sources(client):
    await admin_agent("jira-tools", extra=[{"url": "builtin:jira", "auth_mode": "destination",
                                            "oauth": {"destination": "J", "project": "P"}}])
    made = (await client.post(f"{API}/my/agents", json=body(), **as_role("developer"))).json()
    async with SessionLocal() as s:
        row = await s.get(ChatUserAgent, made["id"])
        row.tools_json = json.dumps(["jira-tools"])
        await s.commit()
    r = await client.post(f"{API}/conversations", json={"agent_ref": made["ref"]},
                          **as_role("developer"))
    assert r.status_code == 201, r.text
    out = (await client.get(f"{API}/conversations/{r.json()['id']}/context",
                            **as_role("developer"))).json()
    assert out["agent"]["tier"] == "basic"
    assert not [t for t in out["tools"] if t.get("agent") == "jira-tools"]


# ---------------------------------------------------------------------------
# Run time
# ---------------------------------------------------------------------------
class Recorder:
    """The default model: records the tool names of each request."""

    def __init__(self) -> None:
        self.tools: list[list[str]] = []

    async def stream(self, messages, info):
        self.tools.append(sorted(t.name for t in info.function_tools))
        yield "answer"


def shared_toolset(tool: str) -> FunctionToolset:
    toolset = FunctionToolset()

    def lookup() -> str:
        return "found"

    toolset.add_function(lookup, name=tool)
    return toolset


def frames(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        out.append((lines["event"], json.loads(lines["data"])))
    return out


async def turn(client, cid: str) -> list[tuple[str, dict]]:
    r = await client.post(f"{API}/conversations/{cid}/messages",
                          files=[("text", (None, "Hello"))])
    assert r.status_code == 200, r.text
    return frames(r.text)


async def test_stored_old_tools_are_never_attached(client, monkeypatch, real_agents_and_mcp):
    model = Recorder()
    orchestrator = Agent(FunctionModel(stream_function=model.stream,
                                       model_name="orchestrator-model"))
    build = SimpleNamespace(specialists={}, in_flight=RunCounter(), shared_toolsets={
        "jira-tools": [shared_toolset("jira_search")],
        "notes": [shared_toolset("notes_list")],
    })
    monkeypatch.setattr(run, "registry",
                        SimpleNamespace(orchestrator=orchestrator, loaded=True, build=build))
    await admin_agent("jira-tools")
    await admin_agent("notes", share=False)
    made = (await client.post(f"{API}/my/agents", json=body())).json()
    async with SessionLocal() as s:
        row = await s.get(ChatUserAgent, made["id"])
        row.tools_json = json.dumps(["jira-tools", "notes"])
        await s.commit()
    cid = (await client.post(f"{API}/conversations", json={"agent_ref": made["ref"]})).json()["id"]
    events = await turn(client, cid)
    assert not any("jira_search" in t or "notes_list" in t for t in model.tools[-1])
    # No note about sources either: they are not read at all.
    assert not [d for e, d in events if e == "message"]
    assert build.in_flight.value == 0


def test_skipped_note_names_consults_and_skills():
    assert user_agents.skipped_note(1, 2) == (
        "Skipped: 1 consult(s) / 2 skill(s) no longer available")


async def test_a_deep_personal_agent_hands_no_old_tools_to_its_sub_agents(
        monkeypatch, real_agents_and_mcp):
    seen: dict[str, Any] = {}
    real = user_agents.deep_toolset

    def spy(config, *, parent_toolsets, **kwargs):
        seen["parents"] = list(parent_toolsets)
        return real(config, parent_toolsets=parent_toolsets, **kwargs)

    monkeypatch.setattr(user_agents, "deep_toolset", spy)
    await admin_agent("src")
    shared = shared_toolset("lookup_x")
    build = SimpleNamespace(specialists={}, in_flight=RunCounter(),
                            shared_toolsets={"src": [shared]})
    row = ChatUserAgent(principal=ALICE, name="Deep", name_key="deep", instructions="x",
                        deep=1, tools_json=json.dumps(["src"]))
    agent, note = await user_agents.build_personal_agent(
        row, model=FunctionModel(stream_function=Recorder().stream), build=build)
    assert note is None
    assert shared not in seen["parents"] and len(seen["parents"]) == 1
    assert shared not in agent._user_toolsets


# ---------------------------------------------------------------------------
# The build
# ---------------------------------------------------------------------------
@pytest.fixture
def binding(monkeypatch):
    """A destination service binding by name; nothing is called."""
    monkeypatch.setenv("DESTINATION_CLIENT_ID", "cid")
    monkeypatch.setenv("DESTINATION_CLIENT_SECRET", "placeholder")
    monkeypatch.setenv("DESTINATION_URI", "https://destination.example.com")
    monkeypatch.setenv("DESTINATION_TOKEN_URL", "https://login.example.com/oauth/token")


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_the_build_keeps_the_shared_tool_sets_and_none_of_an_approver(caplog):
    from pydantic_ai.models.test import TestModel

    from agents import registry as registry_module
    from agents.db import upsert_agent
    from agents.ide.readonly import ReadOnlyGuard

    notes = [{"url": "builtin:sapnotes", "auth_mode": "none"}]
    async with SessionLocal() as s:
        await upsert_agent(s, name="sharer", description="d", instructions="i",
                           mcp_servers=notes, share_tools=True)
        await upsert_agent(s, name="keeper", description="d", instructions="i",
                           mcp_servers=notes)
        await upsert_agent(s, name="approver", description="d", instructions="i",
                           mcp_servers=APPROVING, expose_chat=False)
        await upsert_agent(s, name="sleeper", description="d", instructions="i",
                           mcp_servers=notes, share_tools=True, enabled=False)
    # Past the gate and storage, as a row written by hand.
    await set_admin("approver", share_tools=1)
    caplog.set_level(logging.WARNING)
    real_get_model = registry_module.get_model
    registry_module.get_model = lambda *a, **k: TestModel()
    try:
        build = await registry_module.build_orchestrator()
    finally:
        registry_module.get_model = real_get_model
    assert set(build.shared_toolsets) == {"sharer"}
    shared = build.shared_toolsets["sharer"]
    assert shared and all(isinstance(t, ReadOnlyGuard) for t in shared)
    # The same guarded servers the specialist got; not its function tools.
    assert all(t in build.specialists["sharer"]._user_toolsets for t in shared)
    told = [r for r in caplog.records if "shares nothing" in r.getMessage()]
    assert len(told) == 1 and "approver" in told[0].getMessage()
    assert "BITBUCKET" not in told[0].getMessage()


async def test_storage_refuses_sharing_on_an_approving_agent():
    from agents.db import BITBUCKET_APPROVER_SHARE_MESSAGE, upsert_agent

    async with SessionLocal() as s:
        with pytest.raises(ValueError) as refused:
            await upsert_agent(s, name="approver", description="d", instructions="i",
                               mcp_servers=APPROVING, expose_chat=False, share_tools=True)
    assert str(refused.value) == BITBUCKET_APPROVER_SHARE_MESSAGE
    async with SessionLocal() as s:
        row = await upsert_agent(s, name="plain", description="d", instructions="i",
                                 mcp_servers=[{"url": "builtin:sapnotes", "auth_mode": "none"}],
                                 share_tools="true")
        assert row.share_tools == 0
        row = await upsert_agent(s, name="plain", description="d", instructions="i",
                                 mcp_servers=[{"url": "builtin:sapnotes", "auth_mode": "none"}],
                                 share_tools=True)
        assert row.share_tools == 1 and row.to_dict()["share_tools"] is True
        # Not sent: kept.
        row = await upsert_agent(s, name="plain", description="e", instructions="i",
                                 mcp_servers=[{"url": "builtin:sapnotes", "auth_mode": "none"}])
        assert row.share_tools == 1
