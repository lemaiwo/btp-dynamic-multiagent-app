"""The shared harness of the connector turn tests: a fake ``outlook_mail``
type whose toolset is three function tools (``ToolType``), the web chat app
with the principal bound (``bound_app``), a scripted orchestrator
(``Script``, ``orchestrator``), and the ``client``, ``kind`` and ``_clean``
fixtures.

Imported by ``tests/test_connectors_turn.py``,
``tests/test_connectors_turn_agents.py`` and
``tests/test_connectors_turn_history.py``; import the fixtures by name.
"""

from __future__ import annotations

import asyncio
import json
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
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import my_routes, routes, run  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402

ALICE, BOB = h.ALICE, h.BOB
API = "/chat/api"
MAIL_BODY = "Secret plans of the quarter marker-mail-7731"
SENT_BODY = "Draft body marker-sent-4410"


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


async def _with_result(cid: str, row: Any, text: str) -> str:
    rid = await _decided_request(cid, row)
    async with SessionLocal() as s:
        req = await s.get(ChatConfirmation, rid)
        req.status, req.outcome_code, req.result_text = "done", "done", text
        await s.commit()
    return rid


def _specialist(seen: list[set[str]]) -> Agent:
    async def stream(messages, info):
        seen.append({t.name for t in info.function_tools})
        yield "spec done"

    return Agent(FunctionModel(stream_function=stream, model_name="spec"), name="spec")


def _stored_parts(model_json: str) -> list[dict[str, Any]]:
    return [p for m in json.loads(model_json) for p in m.get("parts", [])]
