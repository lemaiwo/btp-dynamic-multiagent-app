"""What a turn with connectors stores and shows: the stored history (no
mail text, refusals from their code, a turn's own declarations) and the
fixed previews of the tool cards. Harness: ``tests/connectors_turn_helpers.py``.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_turn_history.py -q
"""

# The fixtures are imported by name and taken as parameters by the tests.
# ruff: noqa: F811

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402
from pydantic_ai.toolsets import FunctionToolset  # noqa: E402

from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.db import AgentConfig, SessionLocal  # noqa: E402
from agents.registry import _short_tool_output  # noqa: E402
from agents.run_activity import redact_args  # noqa: E402
from agents.webchat import run  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402
from tests.connectors_turn_helpers import (  # noqa: E402,F401
    ALICE,
    LIST_ACTIVITY,
    MAIL_BODY,
    SENT_BODY,
    Script,
    ToolType,
    _clean,
    _list_summary,
    _stored_parts,
    client,
    connect,
    kind,
    orchestrator,
    stored_model_json,
    turn,
)


# ---------------------------------------------------------------------------
# Stored history and previews
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Declarations of a turn
# ---------------------------------------------------------------------------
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
