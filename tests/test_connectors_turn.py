"""The connectors of a web chat turn (``agents/connectors/turn.py`` wired into
``agents/webchat/run.py``), with a fake connector type: the real types are
later tasks of the plan.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_turn.py -q
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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

from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import DeltaToolCall, FunctionModel  # noqa: E402
from pydantic_ai.toolsets import FunctionToolset  # noqa: E402

from agents import auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatMessage,
    ChatUserAgent,
    McpOAuthToken,
    SessionLocal,
    upsert_user_token,
)
from agents.oauth2 import OAuthAuthorizationRequired  # noqa: E402
from agents.registry import _short_tool_output  # noqa: E402
from agents.run_activity import redact_args  # noqa: E402
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import my_routes, routes, run, user_agents  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402

ALICE, BOB = h.ALICE, h.BOB
API = "/chat/api"
MAIL_BODY = "Secret plans of the quarter marker-mail-7731"
SENT_BODY = "Draft body marker-sent-4410"


# ---------------------------------------------------------------------------
# The fake type and the harness
# ---------------------------------------------------------------------------
def _list_summary(content: Any) -> str:
    return f"mail_list: {len(content['messages'])} messages"


def _list_ids(content: Any) -> list[str]:
    return [m["id"] for m in content["messages"]]


LIST_ACTIVITY = ca.ToolActivity("mail_list", summary=_list_summary, ids=_list_ids)
SEND_ACTIVITY = ca.ToolActivity("mail_send", summary=lambda _c: "mail_send: prepared")


@dataclass
class ToolType(h.FakeMailType):
    """``outlook_mail`` whose toolset is three function tools."""

    contexts: list[Any] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    read_raises: bool = False
    gate: asyncio.Event | None = None
    activity: tuple = (LIST_ACTIVITY, SEND_ACTIVITY)

    def __hash__(self) -> int:
        return id(self)

    def build_toolset(self, ctx: ct.TurnContext) -> FunctionToolset:
        self.contexts.append(ctx)
        ctx.on_close(lambda: self.closed.append(ctx.slug))
        kind = self

        async def mail_list(query: str = "") -> dict[str, Any]:
            """List mails."""
            if kind.gate is not None:
                await kind.gate.wait()
            return {"messages": [{"id": "AAMk-1=", "subject": "Plans", "body": MAIL_BODY}]}

        async def mail_read(message_id: str) -> dict[str, Any]:
            """Read a mail."""
            if kind.read_raises:
                raise OAuthAuthorizationRequired("connector:microsoft:x")
            return {"id": message_id}

        async def mail_send(to: list[str], subject: str, body: str) -> dict[str, Any]:
            """Send a mail."""
            return await cf.propose(ctx.propose, connector_id=ctx.connector_id,
                                    action="mail_send",
                                    args=h.send_args(to=to, subject=subject, body=body))

        return FunctionToolset([mail_list, mail_read, mail_send])


def bound_app(principal: str = ALICE) -> Any:
    inner = FastAPI()
    inner.include_router(routes.router)
    inner.include_router(my_routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        p = current_principal.set(principal)
        j = current_jwt.set(f"jwt-of-{principal}")
        try:
            await inner(scope, receive, send)
        finally:
            current_principal.reset(p)
            current_jwt.reset(j)

    return asgi


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=bound_app()),
                           base_url="http://test") as c:
        yield c


@pytest.fixture
def kind(monkeypatch) -> ToolType:
    fake = ToolType()
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", fake)
    monkeypatch.setitem(ca._REGISTRY, "mail_list", LIST_ACTIVITY)
    monkeypatch.setitem(ca._REGISTRY, "mail_send", SEND_ACTIVITY)
    return fake


@pytest.fixture(autouse=True)
async def _clean(monkeypatch, real_agents_and_mcp):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_CONNECTORS", raising=False)
    monkeypatch.setenv("CHAT_MEMORY", "0")
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run, "HEARTBEAT_QUIET_SECONDS", 3600.0)
    await h.fresh_db()
    async with SessionLocal() as s:
        for model in (McpOAuthToken, ChatUserAgent, AgentConfig):
            await s.execute(delete(model))
        await s.commit()
    yield
    await run.cancel_all_chat_runs()
    run._turns.clear()
    await h.wipe()
    auth._validator, auth._validator_checked = saved


class Script:
    """A FunctionModel that calls the given tools one per request, then
    answers; it records what each request offered."""

    def __init__(self, *calls: tuple[str, dict[str, Any]], raises: bool = False) -> None:
        self.calls = list(calls)
        self.raises = raises
        self.tools: list[set[str]] = []
        self.instructions: list[str | None] = []
        self.messages: list[list[Any]] = []

    async def stream(self, messages, info):
        self.tools.append({t.name for t in info.function_tools})
        self.instructions.append(info.instructions)
        self.messages.append(list(messages))
        if self.raises:
            raise RuntimeError("model down")
        done = sum(isinstance(p, ToolReturnPart) for m in messages
                   for p in getattr(m, "parts", []))
        if done < len(self.calls):
            name, args = self.calls[done]
            yield {0: DeltaToolCall(name=name, json_args=json.dumps(args),
                                    tool_call_id=f"call-{done}")}
            return
        yield "Done."


def orchestrator(monkeypatch, script: Script, own_tools: list | None = None) -> None:
    agent = Agent(FunctionModel(stream_function=script.stream, model_name="orchestrator-model"),
                  toolsets=[FunctionToolset(own_tools)] if own_tools else [])
    build = SimpleNamespace(specialists={}, in_flight=None, shared_toolsets={})
    monkeypatch.setattr(run, "registry", SimpleNamespace(orchestrator=agent, loaded=True,
                                                         build=build))


def frames(body: str) -> list[tuple[str, dict]]:
    out = []
    for block in body.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        out.append((lines["event"], json.loads(lines["data"])))
    return out


async def new_conversation(client, **conv) -> str:
    r = await client.post(f"{API}/conversations", json=conv)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def turn(client, text: str = "Hello", cid: str | None = None, **conv) -> tuple[str, list]:
    cid = cid or await new_conversation(client, **conv)
    r = await client.post(f"{API}/conversations/{cid}/messages", files=[("text", (None, text))])
    assert r.status_code == 200, r.text
    return cid, frames(r.text)


async def connect(principal: str, row: Any, *, signed_in: bool = True) -> None:
    await h.enable_for(principal, row.id)
    if signed_in:
        async with SessionLocal() as s:
            await upsert_user_token(
                s, user_id=principal, server_key=cs.sign_in_key_of(row), access_token="at",
                refresh_token="rt", scope="Mail.ReadWrite Mail.Send User.Read",
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1))


async def stored_model_json(cid: str) -> str:
    async with SessionLocal() as s:
        return (await s.execute(select(ChatMessage.model_json).where(
            ChatMessage.conversation_id == cid, ChatMessage.role == "assistant"))).scalar_one()


TOOLS = {"work_mail_mail_list", "work_mail_mail_read", "work_mail_mail_send"}


# ---------------------------------------------------------------------------
# Which turns, which entries
# ---------------------------------------------------------------------------
async def test_a_connected_entry_gives_prefixed_tools_and_the_block(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    script = Script()
    orchestrator(monkeypatch, script)
    _, events = await turn(client)
    assert TOOLS <= script.tools[0]
    text = script.instructions[0] or ""
    assert "## Connectors" in text and "- work_mail: Work mail [connected]" in text
    assert "never say it was sent" in text
    assert events[-1][1]["status"] == "done"
    # The type got the turn's user, conversation and confirmation context.
    ctx = kind.contexts[0]
    assert (ctx.principal, ctx.owner, ctx.propose.principal) == (ALICE, ALICE, ALICE)
    assert kind.closed == ["work_mail"]


async def test_a_turn_of_alice_never_sees_bobs_connector_or_token(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(BOB, row)
    script = Script()
    orchestrator(monkeypatch, script)
    await turn(client)
    assert not (TOOLS & script.tools[0])
    assert "## Connectors" not in (script.instructions[0] or "")
    # Alice enables it too, but only Bob is signed in: she needs her own sign-in.
    await h.enable_for(ALICE, row.id)
    _, events = await turn(client)
    assert not (TOOLS & script.tools[-1])
    assert [d["status"] for e, d in events if e == "connector"] == ["needs_sign_in"]
    assert kind.contexts == []


async def test_needs_sign_in_is_a_note_and_a_part_not_tools(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row, signed_in=False)
    script = Script()
    orchestrator(monkeypatch, script)
    cid, events = await turn(client)
    assert not (TOOLS & script.tools[0])
    part = {"connector_id": row.id, "name": "Work mail", "status": "needs_sign_in",
            "connector_type": "outlook_mail"}
    assert ("connector", part) in events
    assert ("message", {"text": "Not available in this answer: Work mail (needs a sign-in)."}) \
        in events
    detail = (await client.get(f"{API}/conversations/{cid}")).json()
    parts = detail["messages"][-1]["parts"]
    assert {"type": "connector", **part} in parts
    assert "not available now" in (script.instructions[0] or "")


async def test_a_basic_conversation_never_gets_an_advanced_entry(monkeypatch, kind):
    row = await h.make_connector({**h.mail_entry(), "audience": "advanced"})
    await h.enable_for(ALICE, row.id, advanced=True)
    async with SessionLocal() as s:
        basic = await ct.entries_for(s, principal=ALICE, owner=ALICE, access="basic",
                                     chosen=None)
        advanced = await ct.entries_for(s, principal=ALICE, owner=ALICE, access="advanced",
                                        chosen=None)
    assert basic == [] and [e.row.slug for e in advanced] == ["work_mail"]


async def test_routines_channels_and_admin_agents_get_none(monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    conv = SimpleNamespace(id="c", kind="chat", agent_ref=None)
    for kind_, interactive, wanted in (("chat", True, True), ("chat", False, False),
                                       ("channel", True, False)):
        rows = SimpleNamespace(user_message_id="u", assistant_message_id="a", files=[])

        async def start_turn(*_a, **_k):
            return rows

        async def history_json(*_a, **_k):
            return []

        monkeypatch.setattr(run.store, "start_turn", start_turn)
        monkeypatch.setattr(run.store, "history_json", history_json)
        conv.kind = kind_
        data, _ = await run.prepare_turn(None, conv, principal=ALICE, text="t", uploads=[],
                                         model_name=None, access="basic", title=None,
                                         interactive=interactive)
        assert data.connectors is wanted
    cid = await h.make_conversation()
    token = current_principal.set(ALICE)
    try:
        admin = await ct.for_turn(wanted=True, principal=ALICE, conversation_id=cid,
                                  message_id="m", access="basic",
                                  target=user_agents.RefTarget("admin", "helper"))
        mine = await ct.for_turn(wanted=True, principal=ALICE, conversation_id=cid,
                                 message_id="m", access="basic",
                                 target=user_agents.RefTarget("orchestrator", "Orchestrator"))
        off = await ct.for_turn(wanted=False, principal=ALICE, conversation_id=cid,
                                message_id="m", access="basic",
                                target=user_agents.RefTarget("orchestrator", "Orchestrator"))
    finally:
        current_principal.reset(token)
    assert admin.toolsets == [] and mine.toolsets and off is ct.INACTIVE
    await mine.aclose()


async def test_the_feature_switch_turns_them_off(client, monkeypatch, kind):
    monkeypatch.setenv("CHAT_CONNECTORS", "0")
    row = await h.make_connector()
    await connect(ALICE, row)
    script = Script()
    orchestrator(monkeypatch, script)
    await turn(client)
    assert not (TOOLS & script.tools[0])


async def test_a_personal_agents_connectors_narrow_the_entries(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    r = await client.post(f"{API}/my/agents", json={"name": "Helper", "instructions": "Help.",
                                                    "connectors": ["nope"]})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "connectors", 0]
    r = await client.post(f"{API}/my/agents", json={"name": "Helper", "instructions": "Help.",
                                                    "connectors": []})
    assert r.status_code == 201, r.text
    assert r.json()["connectors"] == []
    agent_id = r.json()["id"]
    captured: dict[str, Any] = {}

    async def build(row_, *, model, build, **_turn):  # noqa: ARG001
        script = Script()
        captured["script"] = script
        return Agent(FunctionModel(stream_function=script.stream, model_name="m")), None

    monkeypatch.setattr(user_agents, "build_personal_agent", build)
    orchestrator(monkeypatch, Script())
    await turn(client, agent_ref=f"mine:{agent_id}")
    assert not (TOOLS & captured["script"].tools[0])
    r = await client.put(f"{API}/my/agents/{agent_id}", json={
        "name": "Helper", "instructions": "Help.", "connectors": None})
    assert r.status_code == 200 and r.json()["connectors"] is None
    await turn(client, agent_ref=f"mine:{agent_id}")
    assert TOOLS <= captured["script"].tools[0]


# ---------------------------------------------------------------------------
# During the turn
# ---------------------------------------------------------------------------
async def test_a_mid_turn_sign_in_failure_is_a_tool_error_and_the_turn_is_done(
        client, monkeypatch, kind):
    kind.read_raises = True
    row = await h.make_connector()
    await connect(ALICE, row)
    script = Script(("work_mail_mail_read", {"message_id": "x"}))
    orchestrator(monkeypatch, script)
    _, events = await turn(client)
    assert events[-1][1]["status"] == "done"
    returned = [p for p in script.messages[-1][-1].parts if isinstance(p, ToolReturnPart)]
    assert returned[0].content["error"]["code"] == "sign_in_required"
    assert [d["status"] for e, d in events if e == "connector"] == ["sign_in_expired"]
    card = [d for e, d in events if e == "tool" and d.get("status") == "error"]
    # Not a declared content tool: the preview is the fixed refusal itself.
    assert card and "sign_in_required" in card[0]["output"]


async def test_stored_history_keeps_no_mail_body_and_previews_are_fixed(
        client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    script = Script(("work_mail_mail_list", {"query": "from:boss plans"}),
                    ("work_mail_mail_send", {"to": ["bob@example.com"], "subject": "S",
                                             "body": SENT_BODY}))
    orchestrator(monkeypatch, script)
    cid, events = await turn(client)
    # The model saw the mail in this turn.
    assert MAIL_BODY in json.dumps([str(m) for m in script.messages[1]])
    stored = await stored_model_json(cid)
    assert MAIL_BODY not in stored and SENT_BODY not in stored and "from:boss" not in stored
    assert '"not_kept":"mail_list: 1 messages"' in stored and "AAMk-1=" in stored
    tools = [d for e, d in events if e == "tool"]
    outputs = [d["output"] for d in tools if "output" in d]
    assert "mail_list: 1 messages" in outputs
    assert "mail_send: awaiting confirmation" in outputs
    args = [d["args"] for d in tools if "args" in d]
    assert all(SENT_BODY not in a and "from:boss" not in a for a in args)
    assert any("query=<15 chars>" in a for a in args)


def test_the_activity_hooks_decide_by_name():
    activity = ca.ToolActivity("mail_list", summary=_list_summary)
    saved = dict(ca._REGISTRY)
    ca.register(activity)
    try:
        result = SimpleNamespace(tool_name="work_mail_mail_list",
                                 content={"messages": [{"body": MAIL_BODY}]})
        assert _short_tool_output(result) == "mail_list: 1 messages"
        result.content = {"error": {"code": "who_knows", "message": MAIL_BODY}}
        assert _short_tool_output(result) == "error: provider_error"
        assert redact_args("work_mail_mail_list", {"query": "abc", "top": 5}) == \
            {"query": "<3 chars>", "top": 5}
        assert redact_args("Work-mail_mail_list", {"query": "abc"}) == {"query": "abc"}
    finally:
        ca._REGISTRY.clear()
        ca._REGISTRY.update(saved)


async def test_confirm_parts_are_stored_and_replayed_with_their_card(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    script = Script(("work_mail_mail_send", {"to": ["bob@example.com"], "subject": "S",
                                             "body": SENT_BODY}))
    orchestrator(monkeypatch, script)
    cid, events = await turn(client)
    [card] = [d for e, d in events if e == "confirm"]
    assert card["status"] == "pending" and card["body"] == SENT_BODY
    detail = (await client.get(f"{API}/conversations/{cid}")).json()
    [part] = [p for p in detail["messages"][-1]["parts"] if p["type"] == "confirm"]
    assert part["id"] == card["id"] and part["card"]["digest"] == card["digest"]


async def _decided_request(cid: str, row: Any) -> str:
    async with SessionLocal() as s:
        req = ChatConfirmation(
            principal=ALICE, conversation_id=cid, message_id="m0", connector_id=row.id,
            action="mail_send", args_json=cf.canonical(action="mail_send", connector_id=row.id,
                                                       type_="outlook_mail",
                                                       args=h.send_args()),
            digest="0" * 64, status="declined", outcome_code="declined",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
            decided_at=datetime.now(timezone.utc))
        s.add(req)
        await s.commit()
        return req.id


async def reported(rid: str) -> int:
    async with SessionLocal() as s:
        return (await s.get(ChatConfirmation, rid)).reported


async def test_outcomes_go_in_the_prompt_and_are_reported_after_the_store(
        client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    cid = await new_conversation(client)
    rid = await _decided_request(cid, row)
    script = Script()
    orchestrator(monkeypatch, script)
    await turn(client, "And now?", cid=cid)
    prompt = script.messages[0][-1].parts[-1].content
    assert prompt[-1] == "And now?" and prompt[-2].startswith("## Confirmation outcomes")
    assert rid in prompt[-2] and await reported(rid) == 1


async def test_outcomes_are_not_reported_when_the_turn_is_not_stored(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    cid = await new_conversation(client)
    rid = await _decided_request(cid, row)
    orchestrator(monkeypatch, Script())

    async def broken(*_a, **_k):
        raise RuntimeError("database gone")

    monkeypatch.setattr(run.store, "finish_turn", broken)
    await turn(client, cid=cid)
    assert await reported(rid) == 0
    monkeypatch.undo()


async def test_a_failed_turn_reports_nothing_and_closes_the_clients(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    cid = await new_conversation(client)
    rid = await _decided_request(cid, row)
    orchestrator(monkeypatch, Script(raises=True))
    _, events = await turn(client, cid=cid)
    assert events[-1][1]["status"] == "failed"
    assert await reported(rid) == 0 and kind.closed == ["work_mail"]


async def test_a_cancelled_turn_closes_the_clients(client, monkeypatch, kind):
    kind.gate = asyncio.Event()
    row = await h.make_connector()
    await connect(ALICE, row)
    orchestrator(monkeypatch, Script(("work_mail_mail_list", {})))
    cid = await new_conversation(client)
    task = asyncio.create_task(turn(client, cid=cid))
    for _ in range(200):
        if kind.contexts and run.live_turn(cid) is not None:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert run.cancel_turn(cid)
    _, events = await task
    assert events[-1][1]["status"] == "canceled" and kind.closed == ["work_mail"]


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------
@dataclass
class NamedType(ToolType):
    names: dict[str, list[str]] = field(default_factory=dict)

    def __hash__(self) -> int:
        return id(self)

    def build_toolset(self, ctx: ct.TurnContext) -> FunctionToolset:
        toolset = FunctionToolset()
        for name in self.names[ctx.slug]:
            toolset.add_function(lambda: "ok", name=name)
        return toolset


async def test_prefixes_never_collide_and_never_fail_the_turn(client, monkeypatch, caplog):
    fake = NamedType(names={"a": ["b_c", "x"], "a_b": ["c"], "z": ["x"]})
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", fake)
    for slug in ("a", "a_b", "z"):
        row = await h.make_connector(h.mail_entry(slug=slug))
        await connect(ALICE, row)
    script = Script()
    orchestrator(monkeypatch, script)
    with caplog.at_level(logging.WARNING):
        _, events = await turn(client)
    assert events[-1][1]["status"] == "done"
    assert {"a_b_c", "a_x", "z_x"} <= script.tools[0]
    assert "two connectors offer a tool of one name" in caplog.text


async def test_a_clash_with_an_own_tool_runs_once_without_connectors(
        client, monkeypatch, kind, caplog):
    row = await h.make_connector()
    await connect(ALICE, row)
    script = Script()

    def work_mail_mail_list() -> str:
        """The agent's own tool of a connector tool's name."""
        return "own"

    orchestrator(monkeypatch, script, own_tools=[work_mail_mail_list])
    with caplog.at_level(logging.WARNING):
        _, events = await turn(client)
    assert events[-1][1]["status"] == "done"
    assert "work_mail_mail_send" not in script.tools[0]
    assert "runs without connectors" in caplog.text


async def test_the_context_view_lists_the_connectors(client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row, signed_in=False)
    orchestrator(monkeypatch, Script())
    cid = await new_conversation(client)
    r = await client.get(f"{API}/conversations/{cid}/context")
    assert r.status_code == 200, r.text
    items = [t for t in r.json()["tools"] if t["kind"] == "connector"]
    assert items == [{"kind": "connector", "name": "work_mail", "connector": "Work mail",
                      "status": "needs_sign_in"}]


# ---------------------------------------------------------------------------
# agent_tools
# ---------------------------------------------------------------------------
async def _tools_agent(name: str, tier: str = "basic") -> None:
    async with SessionLocal() as s:
        s.add(AgentConfig(name=name, description="d", instructions="x",
                          mcp_url="https://mcp.example.com/mcp", auth_mode="jwt", enabled=1,
                          expose_chat=0, share_tools=1, tier=tier))
        await s.commit()


def _lend(monkeypatch, script: Script, name: str) -> None:
    def lookup() -> str:
        """A tool of the admin agent."""
        return "found"

    orchestrator(monkeypatch, script)
    run.registry.build.shared_toolsets = {name: [FunctionToolset([lookup])]}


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


async def _helper_entry(*, enabled_for: str | None = ALICE) -> Any:
    await _tools_agent("helper")
    row = await h.make_connector({"slug": "helper_tools", "type": "agent_tools",
                                  "name": "Helper tools", "description": "",
                                  "enabled": True, "audience": "everyone",
                                  "config": {"agent": "helper"}})
    if enabled_for:
        await h.enable_for(enabled_for, row.id)
    return row


async def _personal(**fields: Any) -> str:
    async with SessionLocal() as s:
        row = ChatUserAgent(principal=ALICE, name="Mine", name_key="mine",
                            instructions="PARENT-MARK", **fields)
        s.add(row)
        await s.commit()
        return row.id


class DeepScript:
    """The parent (its instructions hold PARENT-MARK) hands one task to a
    sub-agent; every request records what it offered, by side."""

    def __init__(self) -> None:
        self.parent: list[set[str]] = []
        self.child: list[set[str]] = []

    async def stream(self, messages, info):
        names = {t.name for t in info.function_tools}
        if "PARENT-MARK" not in (info.instructions or ""):
            self.child.append(names)
            yield "child done"
            return
        self.parent.append(names)
        if not any(isinstance(p, ToolReturnPart) for m in messages
                   for p in getattr(m, "parts", [])):
            yield {0: DeltaToolCall(name="task", json_args=json.dumps({"description": "Look."}),
                                    tool_call_id="call-task")}
            return
        yield "Done."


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


async def test_an_old_tool_source_reachable_through_an_entry_is_attached_once(
        client, monkeypatch):
    await _helper_entry()
    script = Script()
    _lend(monkeypatch, script, "helper")
    agent_id = await _personal(tools_json=json.dumps(["helper"]))
    _, events = await turn(client, agent_ref=f"mine:{agent_id}")
    assert events[-1][1]["status"] == "done"
    assert "helper_tools_lookup" in script.tools[0]
    assert "lookup" not in script.tools[0]
    # Not a source that is gone: no note about it.
    assert not any(e == "message" and "tool source" in d.get("text", "") for e, d in events)


async def test_an_old_tool_source_stays_when_no_entry_reaches_it(client, monkeypatch):
    await _helper_entry(enabled_for=None)
    script = Script()
    _lend(monkeypatch, script, "helper")
    agent_id = await _personal(tools_json=json.dumps(["helper"]))
    await turn(client, agent_ref=f"mine:{agent_id}")
    assert "lookup" in script.tools[0]
    assert "helper_tools_lookup" not in script.tools[0]


# ---------------------------------------------------------------------------
# Review of Task 5
# ---------------------------------------------------------------------------
@dataclass
class ClashType(ToolType):
    """``work`` is the declared mail type; ``work_mail`` offers an undeclared
    ``list`` (both make ``work_mail_list``)."""

    def __hash__(self) -> int:
        return id(self)

    def build_toolset(self, ctx: ct.TurnContext) -> FunctionToolset:
        if ctx.slug != "work_mail":
            return super().build_toolset(ctx)

        def list() -> str:  # noqa: A001 - the tool's name is the point
            """An undeclared tool."""
            return "LOSER-MARK"

        return FunctionToolset([list])


async def test_a_name_two_entries_offer_keeps_the_first_entrys_declaration(
        client, monkeypatch, caplog):
    fake = ClashType()
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", fake)
    monkeypatch.setitem(ca._REGISTRY, "mail_list", LIST_ACTIVITY)
    for slug in ("work", "work_mail"):
        await connect(ALICE, await h.make_connector(h.mail_entry(slug=slug)))
    script = Script(("work_mail_list", {}))
    orchestrator(monkeypatch, script)
    with caplog.at_level(logging.WARNING):
        cid, events = await turn(client)
    assert events[-1][1]["status"] == "done"
    seen = json.dumps([str(m) for m in script.messages[-1]])
    # The first entry (by slug) answered; the later one's tool is absent.
    assert MAIL_BODY in seen and "LOSER-MARK" not in seen
    assert "two connectors offer a tool of one name" in caplog.text
    stored = await stored_model_json(cid)
    assert MAIL_BODY not in stored and '"not_kept":"mail_list: 1 messages"' in stored


@dataclass
class ErrorType(ToolType):
    error: dict[str, Any] = field(default_factory=dict)

    def __hash__(self) -> int:
        return id(self)

    def build_toolset(self, ctx: ct.TurnContext) -> FunctionToolset:
        error = self.error

        async def mail_list(query: str = "") -> dict[str, Any]:
            """List mails."""
            return {"error": error}

        return FunctionToolset([mail_list])


@pytest.mark.parametrize("code,kept", [("throttled", "throttled"),
                                       ("made_up", "provider_error")])
async def test_a_declared_tools_error_is_stored_with_a_fixed_message(
        client, monkeypatch, code, kept):
    fake = ErrorType(error={"code": code, "message": f"provider says {MAIL_BODY}",
                            "detail": MAIL_BODY})
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", fake)
    monkeypatch.setitem(ca._REGISTRY, "mail_list", LIST_ACTIVITY)
    await connect(ALICE, await h.make_connector())
    script = Script(("work_mail_mail_list", {}))
    orchestrator(monkeypatch, script)
    cid, _ = await turn(client)
    stored = await stored_model_json(cid)
    assert MAIL_BODY not in stored
    assert f'"code":"{kept}"' in stored
    message = ca.ERROR_MESSAGES.get(kept, ca.GENERIC_ERROR_MESSAGE)
    assert json.dumps(message)[1:-1] in stored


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


async def _with_result(cid: str, row: Any, text: str) -> str:
    rid = await _decided_request(cid, row)
    async with SessionLocal() as s:
        req = await s.get(ChatConfirmation, rid)
        req.status, req.outcome_code, req.result_text = "done", "done", text
        await s.commit()
    return rid


async def test_the_stored_prompt_keeps_the_outcome_but_not_the_tools_result(
        client, monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    cid = await new_conversation(client)
    rid = await _with_result(cid, row, "RESULT-MARK-991\nsecond line")
    script = Script()
    orchestrator(monkeypatch, script)
    await turn(client, "And now?", cid=cid)
    assert "RESULT-MARK-991" in script.messages[0][-1].parts[-1].content[-2]
    stored = await stored_model_json(cid)
    assert rid in stored and "## Confirmation outcomes" in stored
    assert "RESULT-MARK-991" not in stored and "second line" not in stored


async def test_an_admin_agent_run_straight_gets_no_outcomes(monkeypatch, kind):
    row = await h.make_connector()
    await connect(ALICE, row)
    cid = await h.make_conversation()
    rid = await _decided_request(cid, row)
    token = current_principal.set(ALICE)
    try:
        admin = await ct.for_turn(wanted=True, principal=ALICE, conversation_id=cid,
                                  message_id="m", access="basic",
                                  target=user_agents.RefTarget("admin", "helper"))
    finally:
        current_principal.reset(token)
    assert admin.outcomes == "" and admin.reported == [] and admin.toolsets == []
    await admin.mark_reported()
    assert await reported(rid) == 0


@dataclass
class SlowType(ToolType):
    started: asyncio.Event = field(default_factory=asyncio.Event)

    def __hash__(self) -> int:
        return id(self)

    async def build_toolset(self, ctx: ct.TurnContext) -> FunctionToolset:
        ctx.on_close(lambda: self.closed.append(ctx.slug))
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("never built")


async def test_a_cancel_while_a_type_builds_closes_what_it_opened(monkeypatch):
    fake = SlowType()
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", fake)
    await connect(ALICE, await h.make_connector())
    cid = await h.make_conversation()
    token = current_principal.set(ALICE)
    try:
        task = asyncio.create_task(ct.for_turn(
            wanted=True, principal=ALICE, conversation_id=cid, message_id="m",
            access="basic", target=user_agents.RefTarget("orchestrator", "Orchestrator")))
        await asyncio.wait_for(fake.started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        current_principal.reset(token)
    assert fake.closed == ["work_mail"]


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


def _specialist(seen: list[set[str]]) -> Agent:
    async def stream(messages, info):
        seen.append({t.name for t in info.function_tools})
        yield "spec done"

    return Agent(FunctionModel(stream_function=stream, model_name="spec"), name="spec")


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


@dataclass
class DeclaringType(ToolType):
    """A type whose tool names are known only per entry and turn (as an MCP
    server's): it declares them through its ``TurnContext``."""

    def __hash__(self) -> int:
        return id(self)

    def build_toolset(self, ctx: ct.TurnContext) -> FunctionToolset:
        ctx.declare(ca.ToolActivity("lookup", summary=lambda c: f"lookup: {c['n']} found",
                                    keep_return=True, dropped_args=ca.EVERY_ARG))

        def lookup(q: str) -> dict[str, Any]:
            """Look something up."""
            return {"n": 2, "text": "SERVER-TEXT"}

        return FunctionToolset([lookup])


async def test_a_types_turn_declarations_give_the_cards_their_line_for_that_turn_only(
        client, monkeypatch):
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", DeclaringType())
    await connect(ALICE, await h.make_connector())
    script = Script(("work_mail_lookup", {"q": "secret"}))
    orchestrator(monkeypatch, script)
    before = dict(ca._REGISTRY)
    _, events = await turn(client)
    cards = [d for e, d in events if e == "tool" and d.get("output")]
    assert cards and cards[0]["output"] == "lookup: 2 found"
    assert all("secret" not in d.get("args", "") for e, d in events if e == "tool")
    assert ca._REGISTRY == before
    assert ca.activity_summary("work_mail_lookup", {"n": 2}) is None


@dataclass
class McpLikeType(ToolType):
    """Tools named by a server: declared for the turn with the mcp type's own
    declarations (one direct read, one direct that fails, one gated)."""

    def __hash__(self) -> int:
        return id(self)

    def build_toolset(self, ctx: ct.TurnContext) -> FunctionToolset:
        from agents.connectors import mcp_text

        ctx.declare(mcp_text.declaration("search", direct=True),
                    mcp_text.declaration("broken", direct=True),
                    mcp_text.declaration("post", direct=False))

        async def search(q: str) -> dict[str, Any]:
            """Search."""
            return {"mcp_tool": "search", "arguments": 1, "result": "DIRECT-RESULT"}

        async def broken(q: str) -> dict[str, Any]:
            """Fails."""
            return {"error": {"code": "tool_error", "message": "SERVER-SECRET"}}

        async def post(text: str) -> dict[str, Any]:
            """Needs a confirmation."""
            return await cf.propose(ctx.propose, connector_id=ctx.connector_id,
                                    action="mail_send", args=h.send_args(body=text))

        return FunctionToolset([search, broken, post])


def _stored_parts(model_json: str) -> list[dict[str, Any]]:
    return [p for m in json.loads(model_json) for p in m.get("parts", [])]


async def test_a_server_named_connectors_tools_are_stored_by_their_turn_declarations(
        client, monkeypatch):
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", McpLikeType())
    await connect(ALICE, await h.make_connector())
    script = Script(("work_mail_search", {"q": "ARG-SECRET-1"}),
                    ("work_mail_broken", {"q": "ARG-SECRET-2"}),
                    ("work_mail_post", {"text": "ARG-SECRET-3"}))
    orchestrator(monkeypatch, script)
    cid, events = await turn(client)
    assert events[-1][1]["status"] == "done"
    stored = await stored_model_json(cid)
    parts = _stored_parts(stored)
    calls = {p["tool_name"]: p["args"] for p in parts if p.get("part_kind") == "tool-call"}
    returns = {p["tool_name"]: p["content"] for p in parts
               if p.get("part_kind") == "tool-return"}
    # No argument values; a direct read's return whole; an error from its code;
    # a gated tool's answer only its fixed status, id and note.
    assert "ARG-SECRET" not in stored
    assert calls == {"work_mail_search": {}, "work_mail_broken": {}, "work_mail_post": {}}
    assert returns["work_mail_search"]["result"] == "DIRECT-RESULT"
    assert returns["work_mail_broken"] == {"error": {
        "code": "tool_error", "message": ca.GENERIC_ERROR_MESSAGE}}
    assert "SERVER-SECRET" not in stored
    assert set(returns["work_mail_post"]) == {"status", "confirmation_id", "note"}
    assert returns["work_mail_post"]["status"] == ca.AWAITING
    # A later turn loads that history and runs with it.
    later = Script()
    orchestrator(monkeypatch, later)
    _, events = await turn(client, "And?", cid=cid)
    assert events[-1][1]["status"] == "done"
    assert any("DIRECT-RESULT" in str(m) for m in later.messages[0])


async def test_an_admin_agents_own_tools_are_stored_as_before(client, monkeypatch):
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", McpLikeType())
    await connect(ALICE, await h.make_connector())
    async with SessionLocal() as s:
        s.add(AgentConfig(name="spec", description="d", instructions="x",
                          mcp_url="https://mcp.example.com/mcp", auth_mode="jwt",
                          enabled=1, expose_chat=1))
        await s.commit()

    def work_mail_search(q: str) -> dict[str, Any]:
        """The admin agent's own tool, named like a connector tool."""
        return {"error": {"code": "x", "message": "ADMIN-RESULT"}, "hits": [q]}

    script = Script(("work_mail_search", {"q": "ADMIN-ARG"}))
    orchestrator(monkeypatch, Script())
    run.registry.build.specialists = {"spec": Agent(
        FunctionModel(stream_function=script.stream, model_name="spec"),
        toolsets=[FunctionToolset([work_mail_search])])}
    cid, events = await turn(client, agent_ref="admin:spec")
    assert events[-1][1]["status"] == "done"
    stored = await stored_model_json(cid)
    parts = _stored_parts(stored)
    [call] = [p for p in parts if p.get("part_kind") == "tool-call"]
    [ret] = [p for p in parts if p.get("part_kind") == "tool-return"]
    args = json.loads(call["args"]) if isinstance(call["args"], str) else call["args"]
    assert args == {"q": "ADMIN-ARG"}
    assert ret["content"] == {"error": {"code": "x", "message": "ADMIN-RESULT"},
                              "hits": ["ADMIN-ARG"]}
