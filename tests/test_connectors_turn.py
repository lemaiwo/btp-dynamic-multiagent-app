"""The connectors of a web chat turn (``agents/connectors/turn.py`` wired into
``agents/webchat/run.py``), with a fake connector type: which turns get which
entries, what happens during a turn (sign-in, confirmations, outcomes,
cancel) and tool names. Harness: ``tests/connectors_turn_helpers.py``;
``agent_tools`` and personal agents in ``test_connectors_turn_agents.py``,
the stored history in ``test_connectors_turn_history.py``.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_turn.py -q
"""

# The fixtures are imported by name and taken as parameters by the tests.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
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
from pydantic_ai.messages import ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402
from pydantic_ai.toolsets import FunctionToolset  # noqa: E402

from agents.auth import current_principal  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.db import SessionLocal  # noqa: E402
from agents.webchat import run, user_agents  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402
from tests.connectors_turn_helpers import (  # noqa: E402,F401
    ALICE,
    API,
    BOB,
    SENT_BODY,
    TOOLS,
    Script,
    ToolType,
    _clean,
    _decided_request,
    _with_result,
    client,
    connect,
    kind,
    new_conversation,
    orchestrator,
    reported,
    stored_model_json,
    turn,
)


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


async def test_the_fallback_turn_has_lists_of_its_own():
    from pydantic_ai.exceptions import UserError

    seen: list[ct.ConnectorTurn] = []
    first = ct.ConnectorTurn(toolsets=[FunctionToolset()], attached=["work_mail"],
                             outcomes="O", outcomes_stored="S")

    async def call(t: ct.ConnectorTurn) -> str:
        seen.append(t)
        if len(seen) == 1:
            raise UserError("Tool name conflicts with existing tool: 'work_mail_x'")
        t.reported.append("r")
        t.closers.append(lambda: None)
        t.toolsets.append(FunctionToolset())
        return "ok"

    assert await first.run(call, agent="a", fresh=lambda: True) == "ok"
    fallback = seen[1]
    assert fallback is not ct.INACTIVE
    assert (fallback.outcomes, fallback.outcomes_stored) == ("O", "S")
    assert ct.INACTIVE.reported == [] and ct.INACTIVE.closers == []
    assert ct.INACTIVE.toolsets == []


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


@pytest.mark.parametrize("switches,posts", [
    ({}, set()),
    ({"allow_channel_post": True}, {"teams_post_message", "teams_reply_message"}),
    ({"allow_channel_post": True, "allow_channel_read": False}, {"teams_post_message"}),
    ({"allow_chats": True, "allow_chat_send": True}, {"teams_send_chat_message"}),
])
async def test_a_teams_entry_gives_its_tools_per_switch_in_the_turn(
        client, monkeypatch, kind, switches, posts, caplog):
    """2.67.0: a connected ``teams`` entry builds its Graph toolset (no call
    to Graph) and the turn offers the reads and the posts its switches allow,
    prefixed with the slug; the other entries keep their tools."""
    from datetime import datetime, timedelta, timezone

    from agents.connectors import store as cs
    from agents.connectors import teams_contract as tcon
    from agents.connectors import types as ctypes
    from agents.db import upsert_user_token

    mail = await h.make_connector()
    await connect(ALICE, mail)
    config = {"tenant": h.TENANT, "client_id": h.CLIENT, **switches}
    entry = {**h.mail_entry(slug="ms_entry"), "type": "teams", "name": "Microsoft entry",
             "config": config}
    row = await h.make_connector(entry)
    await connect(ALICE, row)
    async with SessionLocal() as s:  # an empty stored scope is not judged
        await upsert_user_token(s, user_id=ALICE, server_key=cs.sign_in_key_of(row),
                                access_token="at", refresh_token="rt", scope="",
                                expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    script = Script()
    orchestrator(monkeypatch, script)
    with caplog.at_level(logging.WARNING):
        _, events = await turn(client)
    assert "could not be built" not in caplog.text
    assert events[-1][1]["status"] == "done"
    assert TOOLS <= script.tools[0]
    offered = {t.removeprefix("ms_entry_") for t in script.tools[0] if t.startswith("ms_entry_")}
    stored = ctypes.TYPES["teams"].check_config(config)
    assert offered == set(tcon.tools_for(stored))
    assert offered & set(tcon.SEND_TOOLS) == posts


@pytest.mark.parametrize("type_name", ["sharepoint"])
async def test_a_type_without_tools_yet_is_left_out_and_the_turn_is_done(
        client, monkeypatch, kind, type_name, caplog):
    """2.67.0: until its Graph module exists a teams or sharepoint entry has
    no toolset (``NotImplementedError``); the turn leaves it out with a note
    and answers, while the other entries keep their tools."""
    import importlib.util
    from datetime import datetime, timedelta, timezone

    from agents.connectors import store as cs
    from agents.connectors import types as ctypes
    from agents.db import upsert_user_token

    real = ctypes.TYPES[type_name]
    module = "graph_teams" if type_name == "teams" else "graph_files"
    if importlib.util.find_spec(f"agents.connectors.{module}"):
        pytest.skip("a later task delivered the Graph module")
    mail = await h.make_connector()
    await connect(ALICE, mail)
    entry = {**h.mail_entry(slug="ms_entry"), "type": type_name, "name": "Microsoft entry",
             "config": {"tenant": h.TENANT, "client_id": h.CLIENT}}
    row = await h.make_connector(entry)
    await connect(ALICE, row)
    # One sign-in key with the mail entry; an empty stored scope is not judged.
    assert cs.sign_in_key_of(row) == cs.sign_in_key_of(mail)
    async with SessionLocal() as s:
        await upsert_user_token(s, user_id=ALICE, server_key=cs.sign_in_key_of(row),
                                access_token="at", refresh_token="rt", scope="",
                                expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    assert ctypes.TYPES[type_name] is real
    script = Script()
    orchestrator(monkeypatch, script)
    with caplog.at_level(logging.WARNING):
        _, events = await turn(client)
    # Left out as "no tools yet", not as a failure to build.
    assert "could not be built" not in caplog.text
    assert events[-1][1]["status"] == "done"
    assert TOOLS <= script.tools[0]
    assert not any(t.startswith("ms_entry_") for t in script.tools[0])
    assert ("message", {"text": "Not available in this answer: Microsoft entry "
                                "(not available)."}) in events
