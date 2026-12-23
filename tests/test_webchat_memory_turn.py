"""Agent memory in a web chat turn (``agents/webchat/run.py`` with
``agents/webchat/memory_tools.py``).

Memory is on for a turn of a regular web chat conversation (``POST
.../messages``) and a routine's (both through ``run.prepare_turn``) when the
feature (``CHAT_MEMORY``), the user's own switch and, for an admin agent run
straight, the agent's ``chat_memory`` are on; never for a team channel's
turn (it builds its ``TurnInput`` itself). Then the agent that answers gets
the four memory tools, a fixed paragraph of instructions and a delimited
``<memory-index>`` in the user prompt, which is not kept in the stored
history; a save shows as a ``memory`` event and part.

Run:  .venv/bin/python -m pytest tests/test_webchat_memory_turn.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import DeltaToolCall, FunctionModel  # noqa: E402

from agents import auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConversation,
    ChatFile,
    ChatMemoryNote,
    ChatMessage,
    ChatUserSettings,
    SessionLocal,
    init_db,
)
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import memory_store as ms  # noqa: E402
from agents.webchat import memory_tools as mt  # noqa: E402
from agents.webchat import routes, run, store  # noqa: E402

ALICE = "alice@example.com"
API = "/chat/api"
MEMORY_TOOLS = {"memory_list", "memory_read", "memory_save", "memory_delete"}


def bound_app() -> Any:
    inner = FastAPI()
    inner.include_router(routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        p = current_principal.set(ALICE)
        j = current_jwt.set("jwt-of-alice")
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


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_MEMORY", raising=False)
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run, "HEARTBEAT_QUIET_SECONDS", 3600.0)
    await init_db()
    async with SessionLocal() as s:
        for model in (ChatFile, ChatMessage, ChatConversation, ChatMemoryNote,
                      ChatUserSettings, AgentConfig):
            await s.execute(delete(model))
        await s.commit()
    yield
    await run.cancel_all_chat_runs()
    run._turns.clear()
    auth._validator, auth._validator_checked = saved


class Seen:
    """A FunctionModel script that records what the model was offered."""

    def __init__(self, save: bool = False) -> None:
        self.save = save
        self.tools: list[set[str]] = []
        self.instructions: list[str | None] = []
        self.messages: list[list[Any]] = []

    async def stream(self, messages, info):
        self.tools.append({t.name for t in info.function_tools})
        self.instructions.append(info.instructions)
        self.messages.append(list(messages))
        if self.save and not any(isinstance(p, ToolReturnPart) for p in messages[-1].parts):
            yield {0: DeltaToolCall(name="memory_save", json_args=json.dumps(
                {"title": "Prefers tables", "content": "Show figures as tables."}),
                tool_call_id="mem-1")}
            return
        yield "Noted."


def orchestrator(monkeypatch, real_agents_and_mcp, seen: Seen, specialists=None) -> None:
    agent = Agent(FunctionModel(stream_function=seen.stream, model_name="orchestrator-model"))
    build = SimpleNamespace(specialists=specialists or {}, in_flight=None, shared_toolsets={})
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


async def turn(client, text: str = "Hello", **conv) -> tuple[str, list]:
    r = await client.post(f"{API}/conversations", json=conv)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = await client.post(f"{API}/conversations/{cid}/messages",
                          files=[("text", (None, text))])
    assert r.status_code == 200, r.text
    return cid, frames(r.text)


def last_prompt(seen: Seen) -> list[Any]:
    content = seen.messages[0][-1].parts[-1].content
    return content if isinstance(content, list) else [content]


async def add_note(scope: str, title: str, content: str = "c") -> str:
    async with SessionLocal() as s:
        return (await ms.create_note(s, ALICE, scope, title, content,
                                     updated_by=ms.BY_USER)).id


async def test_a_chat_turn_gets_the_tools_the_instructions_and_the_index(
        client, monkeypatch, real_agents_and_mcp):
    await add_note("shared", "Works on BTP")
    await add_note("orchestrator", "Prefers short answers")
    await add_note("admin:other", "Not for the orchestrator")
    seen = Seen()
    orchestrator(monkeypatch, real_agents_and_mcp, seen)
    await turn(client, "What do you know?")
    assert MEMORY_TOOLS <= seen.tools[0]
    assert mt.INSTRUCTIONS in (seen.instructions[0] or "")
    prompt = last_prompt(seen)
    assert prompt[-1] == "What do you know?"
    index = prompt[-2]
    assert index.startswith("<memory-index>") and "Works on BTP" in index
    assert "Prefers short answers" in index and "Not for the orchestrator" not in index


async def test_a_save_is_a_memory_event_and_part_and_the_index_is_not_stored(
        client, monkeypatch, real_agents_and_mcp):
    seen = Seen(save=True)
    orchestrator(monkeypatch, real_agents_and_mcp, seen)
    cid, events = await turn(client, "Remember: tables please")
    memory = [d for e, d in events if e == "memory"]
    async with SessionLocal() as s:
        [row] = await ms.list_notes(s, ALICE)
    assert memory == [{"action": "saved", "note_id": row.id, "title": "Prefers tables",
                       "scope": "orchestrator"}]
    assert (row.scope, row.updated_by, row.conversation_id) == ("orchestrator", "agent", cid)
    detail = (await client.get(f"{API}/conversations/{cid}")).json()
    parts = detail["messages"][-1]["parts"]
    assert {"type": "memory", "action": "saved", "note_id": row.id,
            "title": "Prefers tables", "scope": "orchestrator"} in parts
    async with SessionLocal() as s:
        stored = (await s.execute(
            ChatMessage.__table__.select().where(ChatMessage.conversation_id == cid,
                                                 ChatMessage.role == "assistant")
        )).mappings().one()
    # The index went out (the instructions name its tag), but is not kept.
    assert "<memory-index>\\n" not in stored["model_json"]
    assert "About me (shared" not in stored["model_json"]
    assert "Remember: tables please" in stored["model_json"]


async def test_the_users_switch_turns_it_off(client, monkeypatch, real_agents_and_mcp):
    async with SessionLocal() as s:
        await ms.set_memory_enabled(s, ALICE, False)
    await add_note("shared", "Works on BTP")
    seen = Seen()
    orchestrator(monkeypatch, real_agents_and_mcp, seen)
    await turn(client)
    assert not (MEMORY_TOOLS & seen.tools[0])
    assert mt.INSTRUCTIONS not in (seen.instructions[0] or "")
    assert not any("memory-index" in str(p) for p in last_prompt(seen))


async def test_the_feature_switch_turns_it_off(client, monkeypatch, real_agents_and_mcp):
    monkeypatch.setenv("CHAT_MEMORY", "0")
    seen = Seen()
    orchestrator(monkeypatch, real_agents_and_mcp, seen)
    await turn(client)
    assert not (MEMORY_TOOLS & seen.tools[0])
    assert not any("memory-index" in str(p) for p in last_prompt(seen))


async def _admin_agent(name: str, chat_memory: int) -> None:
    async with SessionLocal() as s:
        s.add(AgentConfig(name=name, description="d", instructions="i",
                          mcp_url="https://mcp.example/mcp", enabled=1, expose_chat=1,
                          chat_memory=chat_memory))
        await s.commit()


@pytest.mark.parametrize("switch", [1, 0])
async def test_an_admin_agent_has_memory_only_with_its_switch(
        client, monkeypatch, real_agents_and_mcp, switch):
    await _admin_agent("btp-admin", switch)
    await add_note("admin:btp-admin", "Landscape is the dev one")
    top, spec = Seen(), Seen()
    specialist = Agent(FunctionModel(stream_function=spec.stream, model_name="spec"))
    orchestrator(monkeypatch, real_agents_and_mcp, top, {"btp-admin": specialist})
    await turn(client, agent_ref="admin:btp-admin")
    assert top.tools == []
    if switch:
        assert MEMORY_TOOLS <= spec.tools[0]
        assert "Landscape is the dev one" in last_prompt(spec)[-2]
    else:
        assert not (MEMORY_TOOLS & spec.tools[0])
        assert len(last_prompt(spec)) == 1


async def test_a_turn_input_built_elsewhere_has_no_memory(
        client, monkeypatch, real_agents_and_mcp):
    """A team channel builds its ``TurnInput`` itself: memory stays off."""
    seen = Seen()
    orchestrator(monkeypatch, real_agents_and_mcp, seen)
    assert run.TurnInput.__dataclass_fields__["memory"].default is False
    r = await client.post(f"{API}/conversations", json={})
    cid = r.json()["id"]
    async with SessionLocal() as s:
        conv = await s.get(ChatConversation, cid)
        conv.status = "running"
        data, _ = await run.prepare_turn(s, conv, principal=ALICE, text="Hi", uploads=[],
                                         model_name=None, access="basic", title=None)
    assert data.memory is True
    data.memory = False
    turn_, queue = run.start_turn(data, {})
    await turn_.task
    assert not (MEMORY_TOOLS & seen.tools[0])


async def test_prepare_turn_has_no_memory_for_a_channel(monkeypatch):
    conv = SimpleNamespace(id="c", kind="channel", agent_ref=None)

    async def fake_start(db, conv, text, files):
        return SimpleNamespace(assistant_message_id="a", user_message_id="u", files=[])

    async def no_history(db, cid):
        return []

    monkeypatch.setattr(store, "start_turn", fake_start)
    monkeypatch.setattr(store, "history_json", no_history)
    data, _ = await run.prepare_turn(None, conv, principal=ALICE, text="x", uploads=[],
                                     model_name=None, access="basic", title=None)
    assert data.memory is False
