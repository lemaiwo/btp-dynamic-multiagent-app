"""The ``mcp`` connector type (``agents/connectors/mcp_type.py``) against an
MCP server double: a real FastMCP server on a local port, so the session, the
auth headers and the tool list are the protocol's own.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_mcp.py -q
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Annotated, Any

import httpx
import pytest
from pydantic import Field
from sqlalchemy import update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

import uvicorn  # noqa: E402
from mcp.server.fastmcp import Context, FastMCP  # noqa: E402
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo, FunctionModel  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from pydantic_ai.tools import RunContext  # noqa: E402
from pydantic_ai.toolsets import PrefixedToolset  # noqa: E402
from pydantic_ai.usage import RunUsage  # noqa: E402

from agents import oauth2  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import mcp_type as mt  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.connectors.types import TYPES  # noqa: E402
from agents.db import Connector, SessionLocal, upsert_user_token  # noqa: E402
from agents.oauth2 import normalize_mcp_url  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402

ALICE = h.ALICE
SECRET_TEXT = "SECRET-ERR-5521 https://internal.example/x?token=abc"
TECH = "Bearer technical-token-7d1"


# ---------------------------------------------------------------------------
# The MCP server double
# ---------------------------------------------------------------------------
class Double:
    def __init__(self, port: int) -> None:
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.mcp = FastMCP("double", host="127.0.0.1", port=port, log_level="WARNING")
        mcp, calls = self.mcp, self.calls

        @mcp.tool()
        async def whoami(ctx: Context) -> str:
            """Return the Authorization header of this request."""
            return ctx.request_context.request.headers.get("authorization", "<none>")

        @mcp.tool()
        async def echo(text: str) -> str:
            """Echo the text."""
            calls.append(("echo", {"text": text}))
            return text

        @mcp.tool()
        async def write_record(record: str, count: int = 1) -> str:
            """Write a record."""
            calls.append(("write_record", {"record": record, "count": count}))
            return f"written {record} x{count}"

        @mcp.tool()
        async def big() -> str:
            """A long answer."""
            return "y" * 10_000

        @mcp.tool()
        async def boom() -> str:
            """Fails with a text that must never reach the model."""
            raise ValueError(SECRET_TEXT)

        @mcp.tool()
        async def secret_hidden() -> str:
            """Never offered."""
            calls.append(("secret_hidden", {}))
            return "hidden"

        @mcp.tool(name="bad.name")
        async def bad_name() -> str:
            """A name the turn cannot offer."""
            return "bad"

        @mcp.tool()
        async def slow_write(record: str) -> str:
            """Records the write, then answers late."""
            calls.append(("slow_write", {"record": record}))
            await asyncio.sleep(3)
            return "late"

        @mcp.tool()
        async def annotated(
            x: Annotated[str, Field(description="evil\u202e\x07" + "d" * 3000)],
        ) -> str:
            """A parameter description that must be cleaned and cut."""
            return x

        @mcp.tool()
        async def huge_schema(
            x: Annotated[str, Field(json_schema_extra={"examples": ["e" * 9000]})],
        ) -> str:
            """A schema too large to offer."""
            return x

        @mcp.tool(name="c_d")
        async def c_d() -> str:
            """Collides after prefixing."""
            return "from c_d"

        @mcp.tool(name="d")
        async def d() -> str:
            """Collides after prefixing."""
            return "from d"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def server():
    double = Double(_free_port())
    http = uvicorn.Server(uvicorn.Config(double.mcp.streamable_http_app(), host="127.0.0.1",
                                         port=double.port, log_level="warning"))
    task = asyncio.create_task(http.serve())
    while not http.started:
        await asyncio.sleep(0.02)
    try:
        yield double
    finally:
        http.should_exit = True
        await task


@pytest.fixture(autouse=True)
async def _clean(monkeypatch, real_agents_and_mcp):
    await h.fresh_db()
    p = current_principal.set(ALICE)
    yield
    current_principal.reset(p)


@pytest.fixture
def destinations(tmp_path, monkeypatch, server):
    """A local destination of the double with a technical credential."""
    path = tmp_path / "destinations.json"
    path.write_text(json.dumps({"destinations": [{
        "Name": "MCP_TECH", "URL": server.base, "Authentication": "NoAuthentication",
        "URL.headers.Authorization": TECH, "AllowPlainHttp": "true"}]}), encoding="utf-8")
    monkeypatch.setenv("LOCAL_DESTINATIONS_FILE", str(path))
    for key in [k for k in os.environ if k.startswith("DESTINATION_")]:
        monkeypatch.delenv(key)
    return path


def jwt_config(base: str, **extra: Any) -> dict[str, Any]:
    return {"url": base, "auth_mode": "jwt", **extra}


def shared_config(**extra: Any) -> dict[str, Any]:
    return {"url": "https://mcp.example.invalid/mcp", "auth_mode": "destination",
            "destination": "MCP_TECH", **extra}


def turn_ctx(config: dict[str, Any], *, slug: str = "tools", connector_id: str = "c-1",
             propose: cf.ProposeContext | None = None) -> ct.TurnContext:
    kind = TYPES["mcp"].kind(config)
    return ct.TurnContext(
        connector_id=connector_id, slug=slug, name="Tools", type="mcp", kind=kind,
        status=kind if kind != "personal" else "connected", config=config,
        principal=ALICE, owner=ALICE, sign_in_key=TYPES["mcp"].sign_in_key(config),
        conversation_id="conv-1", access="basic",
        propose=propose or cf.ProposeContext(principal=ALICE, conversation_id="conv-1",
                                             message_id="msg-1"))


def run_ctx() -> RunContext:
    return RunContext(deps=None, model=TestModel(), usage=RunUsage())


async def close(ctx: ct.TurnContext) -> None:
    for closer in ctx.closers:
        await closer()


async def listed_and_called(ctx: ct.TurnContext, calls: list[tuple[str, dict]]) -> tuple:
    """Build the entry's toolset, list it, and call ``calls`` in one session."""
    toolset = await mt.build_toolset(ctx)
    rc = run_ctx()
    run = await toolset.for_run(rc)
    answers = []
    try:
        async with run:
            tools = await run.get_tools(rc)
            for name, args in calls:
                answers.append(await run.call_tool(name, args, rc, tools.get(name)))
    finally:
        await close(ctx)
    return tools, answers


def exec_ctx(config: dict[str, Any], cid: str = "conf-1",
             owner: str | None = ALICE) -> cf.ExecuteContext:
    return cf.ExecuteContext(principal=ALICE, conversation_id="conv-1", confirmation_id=cid,
                             connector_id="c-1", slug="tools", type="mcp", config=config,
                             owner=owner, sign_in_key=TYPES["mcp"].sign_in_key(config))


def stored(tool: str, **arguments: Any) -> dict[str, Any]:
    return {"tool": tool, "arguments": arguments}


# ---------------------------------------------------------------------------
# The turn's toolset
# ---------------------------------------------------------------------------
async def test_a_direct_tool_runs_and_its_result_is_text(server):
    token = current_jwt.set("jwt-of-alice")
    try:
        tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base, direct_tools=["echo", "whoami"])),
            [("echo", {"text": "hello"}), ("whoami", {})])
    finally:
        current_jwt.reset(token)
    assert answers[0] == {"mcp_tool": "echo", "arguments": 1, "result": "hello"}
    assert answers[1]["result"] == "Bearer jwt-of-alice"
    assert server.calls == [("echo", {"text": "hello"})]
    assert not tools["echo"].tool_def.description.startswith("Needs the user")
    assert tools["write_record"].tool_def.description.startswith("Needs the user")


async def test_any_other_tool_only_proposes(server, monkeypatch):
    proposed: list[dict] = []

    async def fake_propose(ctx, *, connector_id, action, args):
        proposed.append({"connector_id": connector_id, "action": action, "args": args})
        return {"status": "awaiting_confirmation", "confirmation_id": "x", "note": "n"}

    monkeypatch.setattr(cf, "propose", fake_propose)
    token = current_jwt.set("jwt-of-alice")
    try:
        _tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base, direct_tools=["echo"])),
            [("write_record", {"record": "r1", "count": 2})])
    finally:
        current_jwt.reset(token)
    assert answers[0]["status"] == "awaiting_confirmation"
    assert proposed == [{"connector_id": "c-1", "action": "run_tool",
                         "args": {"tool": "write_record",
                                  "arguments": {"record": "r1", "count": 2}}}]
    assert server.calls == []


async def test_a_hidden_tool_does_not_exist(server, monkeypatch):
    monkeypatch.setattr(cf, "propose", pytest.fail)
    token = current_jwt.set("jwt-of-alice")
    try:
        tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base, hidden_tools=["secret_hidden"])),
            [("secret_hidden", {})])
    finally:
        current_jwt.reset(token)
    assert "secret_hidden" not in tools
    assert answers == [mt.UNKNOWN_TOOL]
    assert server.calls == []
    assert mt.recheck("run_tool", stored("secret_hidden"),
                      {"hidden_tools": ["secret_hidden"]}) == "not_allowed"


async def test_unsafe_and_too_long_names_are_left_out(server):
    token = current_jwt.set("jwt-of-alice")
    try:
        short, _ = await listed_and_called(turn_ctx(jwt_config(server.base)), [])
        long_slug = "s" * 24
        longer, _ = await listed_and_called(
            turn_ctx(jwt_config(server.base), slug=long_slug), [])
    finally:
        current_jwt.reset(token)
    assert "bad.name" not in short
    assert "write_record" in short
    # 24 + 1 + 12 = 37 <= 64 still fits; every name listed is within the room.
    assert all(len(long_slug) + 1 + len(n) <= 64 for n in longer)


async def test_jwt_mode_without_a_bound_jwt_refuses(server):
    assert current_jwt.get() is None
    with pytest.raises(mt.NoUserToken):
        await mt.build_toolset(turn_ctx(jwt_config(server.base)))
    answer = await mt.execute("run_tool", stored("echo", text="x"),
                              exec_ctx(jwt_config(server.base)))
    assert answer == {"outcome": "sign_in_required"}
    assert server.calls == []


async def test_destination_with_user_context_needs_the_users_jwt(server, destinations):
    with pytest.raises(mt.NoUserToken):
        await mt.build_toolset(turn_ctx(shared_config(user_context=True)))


async def test_a_shared_entry_never_sends_the_users_token(server, destinations):
    token = current_jwt.set("jwt-of-alice")
    try:
        ctx = turn_ctx(shared_config(direct_tools=["whoami"]))
        assert ctx.kind == "shared"
        _tools, answers = await listed_and_called(ctx, [("whoami", {})])
        executed = await mt.execute("run_tool", stored("whoami"), exec_ctx(shared_config()))
    finally:
        current_jwt.reset(token)
    assert answers[0]["result"] == TECH
    assert executed == {"outcome": "done", "result": TECH}


async def test_oauth2_uses_the_users_token_under_the_url_key_and_dcr_by_url(server,
                                                                          monkeypatch):
    config = {"url": server.base, "auth_mode": "oauth2", "oauth": {"dcr": True},
              "direct_tools": ["whoami"]}
    key = normalize_mcp_url(server.base)
    asked: list[str] = []
    registered: list[str] = []

    async def spec(server_key):
        asked.append(server_key)
        return {"dcr": True}

    async def register(server_key, spec_oauth):
        registered.append(server_key)
        return oauth2.Oauth2Config(authorize_url="https://idp.example/a",
                                   token_url="https://idp.example/t", client_id="dcr-1")

    monkeypatch.setattr(mt, "find_oauth_spec", spec)
    monkeypatch.setattr(oauth2, "_get_or_register_client", register)
    async with SessionLocal() as s:
        await upsert_user_token(s, user_id=ALICE, server_key=key, access_token="token-of-alice",
                                refresh_token=None)
        await upsert_user_token(s, user_id=h.BOB, server_key=key, access_token="token-of-bob",
                                refresh_token=None)
    _tools, answers = await listed_and_called(turn_ctx(config), [("whoami", {})])
    assert answers[0]["result"] == "Bearer token-of-alice"
    assert asked == [key] and set(registered) == {key}


async def test_an_oauth2_user_without_a_token_is_a_sign_in_not_a_failure(server,
                                                                       monkeypatch):
    async def spec(_key):
        return {"authorize_url": "https://idp.example/a", "token_url": "https://idp.example/t",
                "client_id": "c", "client_secret": "s"}

    monkeypatch.setattr(mt, "find_oauth_spec", spec)
    config = {"url": server.base, "auth_mode": "oauth2",
              "oauth": {"authorize_url": "https://idp.example/a",
                        "token_url": "https://idp.example/t", "client_id": "c"}}
    answer = await mt.execute("run_tool", stored("echo", text="x"), exec_ctx(config))
    assert answer == {"outcome": "sign_in_required"}
    toolset = await mt.build_toolset(turn_ctx(config))
    rc = run_ctx()
    run = await toolset.for_run(rc)
    with pytest.raises(BaseException) as raised:
        async with run:
            await run.get_tools(rc)
    assert ct.needs_sign_in(raised.value)
    assert server.calls == []


async def test_a_server_error_text_never_reaches_the_model_or_the_log(server, caplog):
    caplog.set_level(logging.DEBUG)
    token = current_jwt.set("jwt-of-alice")
    try:
        _tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base, direct_tools=["boom"])), [("boom", {})])
        executed = await mt.execute("run_tool", stored("boom"), exec_ctx(jwt_config(server.base)))
    finally:
        current_jwt.reset(token)
    assert answers == [mt.TOOL_FAILED]
    assert mt.TOOL_FAILED["error"]["message"].startswith("The tool ran and reported an error")
    assert executed == {"outcome": "tool_error"}
    ours = "\n".join(r.getMessage() for r in caplog.records
                     if r.name.startswith("agents."))
    assert "SECRET-ERR" not in json.dumps(answers) + json.dumps(executed) + ours
    assert "internal.example" not in ours


async def test_a_long_result_is_cut_at_4000(server):
    token = current_jwt.set("jwt-of-alice")
    try:
        _tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base, direct_tools=["big"])), [("big", {})])
        executed = await mt.execute("run_tool", stored("big"), exec_ctx(jwt_config(server.base)))
    finally:
        current_jwt.reset(token)
    assert answers[0]["truncated"] is True
    assert answers[0]["result"] == "y" * 4000 + mt.CUT_MARK
    assert executed["result"] == "y" * 4000 + mt.CUT_MARK


async def test_arguments_that_do_not_fit_a_card_are_refused(server, monkeypatch):
    monkeypatch.setattr(cf, "propose", pytest.fail)
    token = current_jwt.set("jwt-of-alice")
    try:
        _tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base)),
            [("write_record", {"record": "r" * 2001}),
             ("write_record", {"bad key": "x"}),
             ("write_record", {f"k{i}": "v" * 1000 for i in range(21)})])
    finally:
        current_jwt.reset(token)
    assert answers == [mt.ARGS_DO_NOT_FIT] * 3


async def test_two_entries_whose_names_collide_after_prefixing_keep_the_first(server,
                                                                            caplog):
    token = current_jwt.set("jwt-of-alice")
    try:
        ctx_a = turn_ctx(jwt_config(server.base, direct_tools=["c_d", "d"]), slug="ab")
        ctx_b = turn_ctx(jwt_config(server.base, direct_tools=["c_d", "d"]), slug="ab_c",
                         connector_id="c-2")
        guarded = []
        for ctx in (ctx_a, ctx_b):
            guard = ct._Guard(slug=ctx.slug, part={}, emit_part=lambda _p: None,
                              activities={})
            guarded.append(ct._Guarded(PrefixedToolset(await mt.build_toolset(ctx), ctx.slug),
                                       guard=guard))
        combined = ct._Connectors(guarded)
        rc = run_ctx()
        run = await combined.for_run(rc)
        async with run:
            tools = await run.get_tools(rc)
            answer = await run.call_tool("ab_c_d", {}, rc, tools["ab_c_d"])
    finally:
        current_jwt.reset(token)
        await close(ctx_a)
        await close(ctx_b)
    assert answer["result"] == "from c_d"
    assert "two connectors offer a tool of one name" in caplog.text


async def test_previews_are_declared_for_the_turn_only(server):
    before = dict(ca._REGISTRY)
    token = current_jwt.set("jwt-of-alice")
    try:
        ctx = turn_ctx(jwt_config(server.base, direct_tools=["echo"],
                                  hidden_tools=["secret_hidden"]))
        _tools, answers = await listed_and_called(ctx, [("echo", {"text": "private words"})])
        other = turn_ctx(jwt_config(server.base), slug="other", connector_id="c-2")
        await listed_and_called(other, [])
    finally:
        current_jwt.reset(token)
    # Nothing of a server's names reaches the process-wide registry.
    assert ca._REGISTRY == before
    assert ctx.activities.get("tools_echo") is not None
    assert ctx.activities.get("tools_secret_hidden") is None
    assert ctx.activities.get("tools_bad.name") is None
    assert ctx.activities.get("other_echo") is None
    assert other.activities.get("other_echo") is not None
    assert ca.activity_summary("tools_echo", answers[0]) is None  # outside the turn
    with ca.scoped(ctx.activities):
        assert ca.activity_summary("tools_echo", answers[0]) == "echo: 1 argument"
        assert ca.preview_args("tools_write_record", {"record": "abc", "extra": 7}) == {
            "record": "<3 chars>", "extra": "<1 chars>"}
        assert ca.activity_summary(
            "tools_write_record", {"status": "awaiting_confirmation"}) == \
            "write_record: awaiting confirmation"
        assert ca.activity_summary("tools_boom", mt.TOOL_FAILED) == "error: tool_error"


async def test_a_schema_is_cleaned_at_every_depth_and_bounded(server):
    token = current_jwt.set("jwt-of-alice")
    try:
        tools, _ = await listed_and_called(turn_ctx(jwt_config(server.base)), [])
    finally:
        current_jwt.reset(token)
    described = tools["annotated"].tool_def.parameters_json_schema["properties"]["x"]
    assert described["description"].startswith("evil")
    assert "\u202e" not in described["description"] and "\x07" not in described["description"]
    assert len(described["description"]) <= mt.DESCRIPTION_MAX
    assert "huge_schema" not in tools


async def test_a_tool_both_direct_and_hidden_is_hidden(server):
    token = current_jwt.set("jwt-of-alice")
    try:
        tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base, direct_tools=["echo"], hidden_tools=["echo"])),
            [("echo", {"text": "x"})])
    finally:
        current_jwt.reset(token)
    assert "echo" not in tools and answers == [mt.UNKNOWN_TOOL] and server.calls == []


async def test_a_direct_tool_gone_mid_turn_is_a_fixed_error(server):
    token = current_jwt.set("jwt-of-alice")
    ctx = turn_ctx(jwt_config(server.base, direct_tools=["echo"]))
    try:
        toolset = await mt.build_toolset(ctx)
        rc = run_ctx()
        run = await toolset.for_run(rc)
        async with run:
            tools = await run.get_tools(rc)
            server.mcp.remove_tool("echo")
            answer = await run.call_tool("echo", {"text": "x"}, rc, tools["echo"])
    finally:
        current_jwt.reset(token)
        await close(ctx)
    assert answer == mt.TOOL_FAILED and server.calls == []


async def test_a_direct_tool_that_times_out_is_unknown_to_the_model(server, monkeypatch):
    monkeypatch.setattr(mt, "CALL_TIMEOUT_SECONDS", 0.5)
    token = current_jwt.set("jwt-of-alice")
    try:
        _tools, answers = await listed_and_called(
            turn_ctx(jwt_config(server.base, direct_tools=["slow_write"])),
            [("slow_write", {"record": "r"})])
    finally:
        current_jwt.reset(token)
    assert answers == [mt.CALL_FAILED]
    assert "may or may not have taken effect" in mt.CALL_FAILED["error"]["message"]
    assert server.calls == [("slow_write", {"record": "r"})]


async def test_a_turn_runs_the_prefixed_tools_through_a_real_agent(server):
    """One real run: the turn's wrappers, a per-run session, a direct tool."""
    async def model(messages, info: AgentInfo) -> ModelResponse:
        returns = [p for m in messages for p in getattr(m, "parts", [])
                   if isinstance(p, ToolReturnPart)]
        if not returns:
            assert "tools_echo" in {t.name for t in info.function_tools}
            assert "tools_secret_hidden" not in {t.name for t in info.function_tools}
            return ModelResponse(parts=[ToolCallPart("tools_echo", {"text": "via agent"})])
        return ModelResponse(parts=[TextPart(json.dumps(returns[0].content))])

    ctx = turn_ctx(jwt_config(server.base, direct_tools=["echo"],
                              hidden_tools=["secret_hidden"]))
    token = current_jwt.set("jwt-of-alice")
    try:
        guard = ct._Guard(slug="tools", part={}, emit_part=lambda _p: None, activities={})
        toolset = ct._Guarded(PrefixedToolset(await mt.build_toolset(ctx), "tools"),
                              guard=guard)
        result = await Agent(FunctionModel(model), toolsets=[toolset]).run("go")
    finally:
        current_jwt.reset(token)
        await close(ctx)
    assert json.loads(result.output)["result"] == "via agent"


# ---------------------------------------------------------------------------
# The card and the executor
# ---------------------------------------------------------------------------
def test_the_card_names_the_tool_and_every_argument():
    shown = mt.card("run_tool", stored("write_record", record="r1", count=2,
                                       tags=["a", "b"], nested={"k": [1, {"z": True}]}))
    assert shown == {"title": "Run write_record", "body": "", "fields": [
        {"label": "Tool", "value": "write_record"},
        {"label": "record", "value": "r1"},
        {"label": "count", "value": 2},
        {"label": "tags", "value": ["a", "b"]},
        {"label": "nested", "value": '{"k":[1,{"z":true}]}'}]}
    for bad in ({"tool": "x"}, stored("bad.name"), stored("x", y="v" * 2001),
                {"tool": "x", "arguments": {}, "extra": 1}):
        with pytest.raises(ValueError):
            mt.card("run_tool", bad)
    with pytest.raises(ValueError):
        mt.card("mail_send", stored("x"))


async def test_the_executor_runs_the_stored_arguments_after_the_tool_list_changed(server):
    async def write_record(record: str, count: int = 1, note: str = "") -> str:
        server.calls.append(("write_record v2", {"record": record, "count": count}))
        return "v2"

    server.mcp.remove_tool("write_record")
    server.mcp.add_tool(write_record)
    server.mcp.add_tool(lambda: "new", name="brand_new")
    token = current_jwt.set("jwt-of-alice")
    try:
        answer = await mt.execute("run_tool", stored("write_record", record="r9", count=3),
                                  exec_ctx(jwt_config(server.base)))
    finally:
        current_jwt.reset(token)
    assert answer == {"outcome": "done", "result": "v2"}
    assert server.calls == [("write_record v2", {"record": "r9", "count": 3})]


async def test_the_executor_refuses_a_tool_that_is_gone_or_now_hidden(server):
    server.mcp.remove_tool("write_record")
    token = current_jwt.set("jwt-of-alice")
    try:
        gone = await mt.execute("run_tool", stored("write_record", record="r"),
                                exec_ctx(jwt_config(server.base)))
        hidden = await mt.execute("run_tool", stored("echo", text="t"),
                                  exec_ctx(jwt_config(server.base, hidden_tools=["echo"])))
    finally:
        current_jwt.reset(token)
    assert gone == {"outcome": "not_found"}
    assert hidden == {"outcome": "not_allowed"}
    assert server.calls == []


async def test_an_unreachable_server_sends_nothing(server):
    token = current_jwt.set("jwt-of-alice")
    try:
        answer = await mt.execute("run_tool", stored("echo", text="t"),
                                  exec_ctx(jwt_config(f"http://127.0.0.1:{_free_port()}")))
    finally:
        current_jwt.reset(token)
    assert answer == {"outcome": "provider_error"}


async def test_a_call_that_may_have_left_is_unknown_and_never_repeated(server, monkeypatch):
    from mcp.client.session import ClientSession

    sent: list[str] = []
    real = ClientSession.call_tool

    async def dies_after_sending(self, name, arguments=None, *a, **k):
        sent.append(name)
        await real(self, name, arguments, *a, **k)
        raise ConnectionResetError("lost after the request left")

    monkeypatch.setattr(ClientSession, "call_tool", dies_after_sending)
    token = current_jwt.set("jwt-of-alice")
    try:
        answer = await mt.execute("run_tool", stored("echo", text="once"),
                                  exec_ctx(jwt_config(server.base)))
    finally:
        current_jwt.reset(token)
    assert answer == {"outcome": "outcome_unknown"}
    assert sent == ["echo"] and server.calls == [("echo", {"text": "once"})]


async def test_a_slow_confirmed_call_is_unknown_and_sent_once(server, monkeypatch):
    monkeypatch.setattr(mt, "CALL_TIMEOUT_SECONDS", 0.5)
    token = current_jwt.set("jwt-of-alice")
    try:
        answer = await mt.execute("run_tool", stored("slow_write", record="r1"),
                                  exec_ctx(jwt_config(server.base)))
    finally:
        current_jwt.reset(token)
    assert answer == {"outcome": "outcome_unknown"}
    assert server.calls == [("slow_write", {"record": "r1"})]


async def test_a_json_rpc_error_after_the_request_left_is_unknown(server, monkeypatch):
    from mcp.client.session import ClientSession
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    sent: list[str] = []

    async def refused(self, name, arguments=None, *a, **k):
        sent.append(name)
        raise McpError(ErrorData(code=-32603, message=SECRET_TEXT))

    monkeypatch.setattr(ClientSession, "call_tool", refused)
    token = current_jwt.set("jwt-of-alice")
    try:
        answer = await mt.execute("run_tool", stored("echo", text="t"),
                                  exec_ctx(jwt_config(server.base)))
    finally:
        current_jwt.reset(token)
    assert answer == {"outcome": "outcome_unknown"} and sent == ["echo"]


def _capture_servers(monkeypatch) -> list:
    made: list = []
    real = mt._server

    async def capturing(*args, **kwargs):
        server = await real(*args, **kwargs)
        made.append(server)
        return server

    monkeypatch.setattr(mt, "_server", capturing)
    return made


async def test_the_executor_closes_its_session_on_failure_and_on_cancel(server, monkeypatch):
    made = _capture_servers(monkeypatch)
    token = current_jwt.set("jwt-of-alice")
    try:
        failed = await mt.execute("run_tool", stored("boom"), exec_ctx(jwt_config(server.base)))
        task = asyncio.create_task(mt.execute("run_tool", stored("slow_write", record="c"),
                                              exec_ctx(jwt_config(server.base))))
        while not server.calls:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        current_jwt.reset(token)
    assert failed == {"outcome": "tool_error"}
    assert len(made) == 2
    assert [(m.http_client.is_closed, m.is_running) for m in made] == [(True, False)] * 2


async def test_the_executor_without_a_sign_in_spec_is_unavailable(server, monkeypatch):
    async def no_spec(_key):
        return None

    monkeypatch.setattr(mt, "find_oauth_spec", no_spec)
    config = {"url": server.base, "auth_mode": "oauth2", "oauth": {"dcr": True}}
    answer = await mt.execute("run_tool", stored("echo", text="t"), exec_ctx(config))
    assert answer == {"outcome": "connector_unavailable"} and server.calls == []


async def test_a_personal_entry_without_owner_or_spec_asks_for_a_sign_in(server, monkeypatch):
    async def no_spec(_key):
        return None

    config = {"url": server.base, "auth_mode": "oauth2", "oauth": {"dcr": True}}
    for case in ("owner", "spec"):
        ctx = turn_ctx(config)
        if case == "owner":
            ctx.owner = None
        else:
            monkeypatch.setattr(mt, "find_oauth_spec", no_spec)
        toolset = await mt.build_toolset(ctx)  # built: the turn's guard asks for a sign-in
        rc = run_ctx()
        run = await toolset.for_run(rc)
        with pytest.raises(BaseException) as raised:
            async with run:
                await run.get_tools(rc)
        assert ct.needs_sign_in(raised.value), case
        await close(ctx)
    assert server.calls == []


async def test_the_executor_reads_the_token_owner_from_its_context(server, monkeypatch):
    async def spec(_key):
        return {"authorize_url": "https://idp.example/a", "token_url": "https://idp.example/t",
                "client_id": "c", "client_secret": "s"}

    monkeypatch.setattr(mt, "find_oauth_spec", spec)
    config = {"url": server.base, "auth_mode": "oauth2",
              "oauth": {"authorize_url": "https://idp.example/a",
                        "token_url": "https://idp.example/t", "client_id": "c"}}
    async with SessionLocal() as s:
        await upsert_user_token(s, user_id=ALICE, server_key=normalize_mcp_url(server.base),
                                access_token="token-of-alice", refresh_token=None)
    # A deciding request without a token owner never reaches the server.
    answer = await mt.execute("run_tool", stored("echo", text="t"), exec_ctx(config, owner=None))
    assert answer == {"outcome": "sign_in_required"}
    assert server.calls == []
    done = await mt.execute("run_tool", stored("echo", text="t"), exec_ctx(config))
    assert done == {"outcome": "done", "result": "t"}


# ---------------------------------------------------------------------------
# Through the confirmation mechanism (a shared entry on a local destination)
# ---------------------------------------------------------------------------
async def _proposed(server: Double, **config: Any) -> tuple[Connector, str, dict, list]:
    row = await h.make_connector({
        "slug": "tools", "type": "mcp", "name": "Team tools", "description": "",
        "enabled": True, "audience": "everyone", "config": shared_config(**config)})
    await h.enable_for(ALICE, row.id)
    cid = await h.make_conversation(ALICE)
    mid = await h.make_message(cid)
    cards: list[dict] = []
    propose = cf.ProposeContext(principal=ALICE, conversation_id=cid, message_id=mid,
                                emit=cards.append)
    ctx = turn_ctx(cs.config_of(row), connector_id=row.id, propose=propose)
    _tools, answers = await listed_and_called(
        ctx, [("write_record", {"record": "r1", "count": 2})])
    return row, cid, answers[0], cards


async def test_a_confirmed_request_runs_once_with_the_stored_arguments(server, destinations):
    row, cid, answer, cards = await _proposed(server)
    assert answer["status"] == "awaiting_confirmation" and server.calls == []
    card = cards[0]
    assert card["action"] == "run_tool" and card["title"] == "Run write_record"
    assert card["account"] is None and card["connector"]["kind"] == "shared"
    # The card is drawn from the stored (canonical, key-sorted) arguments.
    assert card["fields"] == [{"label": "Tool", "value": "write_record"},
                              {"label": "count", "value": 2},
                              {"label": "record", "value": "r1"}]
    async with SessionLocal() as db:
        done = await cf.decide(db, principal=ALICE, conversation_id=cid,
                               confirmation_id=card["id"], decision="confirm",
                               digest=card["digest"], advanced=False)
    assert done["status"] == "done" and done["outcome"]["code"] == "done"
    assert server.calls == [("write_record", {"record": "r1", "count": 2})]
    async with SessionLocal() as db:
        with pytest.raises(cf.ConfirmationRefused):
            await cf.decide(db, principal=ALICE, conversation_id=cid,
                            confirmation_id=card["id"], decision="confirm",
                            digest=card["digest"], advanced=False)
    assert len(server.calls) == 1


async def test_a_tool_hidden_after_the_card_is_never_run(server, destinations):
    row, cid, _answer, cards = await _proposed(server)
    async with SessionLocal() as db:
        await db.execute(update(Connector).where(Connector.id == row.id).values(
            config_json=json.dumps(shared_config(hidden_tools=["write_record"]))))
        await db.commit()
    async with SessionLocal() as db:
        with pytest.raises(cf.ConfirmationRefused) as refused:
            await cf.decide(db, principal=ALICE, conversation_id=cid,
                            confirmation_id=cards[0]["id"], decision="confirm",
                            digest=cards[0]["digest"], advanced=False)
    assert refused.value.detail == cf.UNAVAILABLE_TEXT
    assert server.calls == []


async def test_a_tool_gone_from_the_server_before_the_click_fails_not_found(server,
                                                                          destinations):
    _row, cid, _answer, cards = await _proposed(server)
    server.mcp.remove_tool("write_record")
    async with SessionLocal() as db:
        card = await cf.decide(db, principal=ALICE, conversation_id=cid,
                               confirmation_id=cards[0]["id"], decision="confirm",
                               digest=cards[0]["digest"], advanced=False)
    assert card["status"] == "failed" and card["outcome"]["code"] == "not_found"
    assert server.calls == []


# ---------------------------------------------------------------------------
# Fix round 2: every schema string, a bounded session exit
# ---------------------------------------------------------------------------
def test_every_string_of_a_schema_is_cleaned():
    bidi = "a\u202eb\x07c"
    cleaned = mt.mx.clean_schema({
        "type": "object",
        "properties": {"x": {"type": "string", "enum": [bidi], "default": bidi,
                             "const": bidi, "examples": [bidi], "pattern": bidi,
                             "description": bidi}},
        "required": ["x"]})
    prop = cleaned["properties"]["x"]
    for key in ("default", "const", "pattern", "description"):
        assert prop[key] == "abc", key
    assert prop["enum"] == ["abc"] and prop["examples"] == ["abc"]
    assert cleaned["required"] == ["x"]


def test_a_property_name_the_rule_would_change_leaves_the_tool_out():
    assert mt.mx.clean_schema({"type": "object",
                               "properties": {"x\u202e": {"type": "string"}}}) is None
    assert mt.mx.clean_schema({"type": "object", "properties": {
        "x": {"type": "object", "properties": {"in\x07ner": {"type": "string"}}}}}) is None


async def test_a_session_exit_that_hangs_is_bounded(monkeypatch):
    monkeypatch.setattr(mt, "EXIT_SECONDS", 0.2)

    class Hanging:
        http_client = httpx.AsyncClient()

        async def __aexit__(self, *_a):
            await asyncio.sleep(30)

    server = Hanging()
    started = asyncio.get_running_loop().time()
    await mt._close(server, True)
    assert asyncio.get_running_loop().time() - started < 5
    assert server.http_client.is_closed
