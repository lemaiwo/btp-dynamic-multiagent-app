"""``ask_<slug>`` of the Joule Work MCP server (``agents/joule_mcp_ask.py``).

Driven like ``tests/test_joule_mcp.py`` (the ``mcp`` client over
``httpx.ASGITransport`` behind the real ``JWTBindingMiddleware``), with fake
specialists in the build that record what they see:

* the run acts as the caller: principal, JWT, claims and tier bound inside
  the handler (the SDK runs handlers in the lifespan's task group, so the
  request's own contextvars are not visible there), never another caller's;
* ``run_usage_limits()``, ``calling_agent(<name>)``, a fresh ``nexus_run``
  id, the build's ``in_flight`` counter held for the run and released after;
* ``conversation_id``: history per (principal, slug, id), a new id when none
  was sent, refused when malformed (the argument named, its value not);
* an answer over 60,000 characters is ``result_too_large``, never cut;
* a failed run answers the exception class and a fixed sentence, never its
  text; an agent switched off meanwhile is the fixed "unknown tool".

Run:  pytest tests/test_joule_mcp_ask.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import pytest  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from agents import access, auth, joule_mcp, joule_mcp_ask  # noqa: E402
from agents.nexus import context as nexus_context  # noqa: E402
from agents.registry import RunCounter, registry  # noqa: E402
from agents.shared import run_usage_limits  # noqa: E402
from tests.test_joule_mcp import BASE, TOKENS, _http, _StubValidator  # noqa: E402

SECRET_TEXT = "secret-exception-text https://host.example/x?token=abc"


class _Result:
    def __init__(self, output: str, messages: list[Any]):
        self.output = output
        self._messages = messages

    def all_messages(self) -> list[Any]:
        return list(self._messages)


class FakeAgent:
    """A specialist that records the identity and context it runs in."""

    def __init__(self, build: Any, answer: Any = None, fail: BaseException | None = None):
        self.build = build
        self.answer = answer or (lambda q, h: f"answer to {q} after {len(h)}")
        self.fail = fail
        self.seen: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None
        self.arrived = 0
        self.expect = 0

    async def run(self, prompt: str, *, message_history: Any = None,
                  usage_limits: Any = None, **kwargs: Any) -> _Result:
        history = list(message_history or [])
        record: dict[str, Any] = {
            "prompt": prompt,
            "history": history,
            "principal": auth.current_principal.get(),
            "jwt": auth.current_jwt.get(),
            "claims": auth.current_claims.get(),
            "access": access.current_access.get(),
            "agent": nexus_context.current_agent_name.get(),
            "run_id": nexus_context.current_nexus_run_id.get(),
            "in_flight": self.build.in_flight.value,
            "usage_limits": usage_limits,
            "kwargs": kwargs,
        }
        self.seen.append(record)
        if self.gate is not None:
            self.arrived += 1
            if self.arrived >= self.expect:
                self.gate.set()
            await asyncio.wait_for(self.gate.wait(), 5)
            # The identity must still be this caller's after the other ran.
            record["principal_after"] = auth.current_principal.get()
            record["jwt_after"] = auth.current_jwt.get()
        if self.fail is not None:
            raise self.fail
        out = self.answer(prompt, history)
        return _Result(out, history + [prompt, out])


CONFIGS = [
    {"name": "Alpha", "description": "Alpha", "tier": "basic"},
    {"name": "Beta", "description": "Beta", "tier": "advanced"},
]


@pytest.fixture
def validator(monkeypatch):
    v = _StubValidator(TOKENS)
    monkeypatch.setattr(auth, "_validator", v)
    monkeypatch.setattr(auth, "_validator_checked", True)
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    return v


@pytest.fixture
def build(monkeypatch):
    b = SimpleNamespace(
        joule_agents={"alpha-one": "Alpha", "beta": "Beta"},
        configs=list(CONFIGS),
        in_flight=RunCounter(),
        specialists={},
    )
    b.specialists["Alpha"] = FakeAgent(b)
    b.specialists["Beta"] = FakeAgent(b)
    monkeypatch.setattr(registry, "_build", b)
    joule_mcp_ask.store.__init__()  # a fresh conversation store per test
    return b


async def _call(session: ClientSession, tool: str, args: dict[str, Any]):
    return await session.call_tool(tool, args)


async def _with_session(token: str, fn):
    async with _http(token) as http:
        async with streamable_http_client(
            f"{BASE}/mcp/agents/", http_client=http, terminate_on_close=False
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await fn(session)


async def _ask(token: str, tool: str, args: dict[str, Any]):
    async with joule_mcp.running():
        return await _with_session(token, lambda s: _call(s, tool, args))


def _payload(result) -> dict[str, Any]:
    assert not result.isError, result.content[0].text
    assert len(result.content) == 1 and result.content[0].type == "text"
    return json.loads(result.content[0].text)


# --------------------------------------------------------------------------
# The run acts as the caller
# --------------------------------------------------------------------------
async def test_ask_runs_the_specialist_as_the_caller(validator, build):
    result = await _ask("basic", "ask_alpha_one", {"question": "hello"})
    body = _payload(result)
    assert body["answer"] == "answer to hello after 0"
    # One answer form: the text content only (no output schema is declared,
    # so the SDK does not require structuredContent).
    assert result.structuredContent is None
    seen = build.specialists["Alpha"].seen
    assert len(seen) == 1
    s = seen[0]
    assert s["prompt"] == "hello"
    assert s["principal"] == auth._principal_claim(TOKENS["basic"])
    assert s["jwt"] == "basic"
    assert s["claims"] == TOKENS["basic"]
    assert s["access"] == access.BASIC
    assert s["agent"] == "Alpha"
    assert s["run_id"] and len(s["run_id"]) <= 64
    assert s["in_flight"] == 1
    assert s["usage_limits"].request_limit == run_usage_limits().request_limit
    # Released after the run.
    assert build.in_flight.value == 0


async def test_advanced_caller_runs_at_advanced_tier(validator, build):
    await _ask("dev", "ask_beta", {"question": "q"})
    assert build.specialists["Beta"].seen[0]["access"] == access.ADVANCED


async def test_each_run_gets_its_own_nexus_run_id(validator, build):
    await _ask("basic", "ask_alpha_one", {"question": "a"})
    await _ask("basic", "ask_alpha_one", {"question": "b"})
    ids = [s["run_id"] for s in build.specialists["Alpha"].seen]
    assert ids[0] != ids[1]


async def test_two_concurrent_callers_never_see_each_other(validator, build):
    agent = build.specialists["Alpha"]
    agent.gate = asyncio.Event()
    agent.expect = 2
    async with joule_mcp.running():
        a, b = await asyncio.gather(
            _with_session("basic", lambda s: _call(s, "ask_alpha_one", {"question": "A"})),
            _with_session("dev", lambda s: _call(s, "ask_alpha_one", {"question": "B"})),
        )
    assert not a.isError and not b.isError
    by_prompt = {s["prompt"]: s for s in agent.seen}
    for prompt, token in (("A", "basic"), ("B", "dev")):
        s = by_prompt[prompt]
        expected = auth._principal_claim(TOKENS[token])
        assert s["principal"] == s["principal_after"] == expected
        assert s["jwt"] == s["jwt_after"] == token
    assert by_prompt["A"]["principal"] != by_prompt["B"]["principal"]
    assert build.in_flight.value == 0


async def test_no_jwt_bound_refuses_without_a_run(validator, build):
    # A caller whose token cannot be bound never runs as anybody else (nor
    # as the app): a fixed refusal, and nothing runs.
    offer = joule_mcp.offered(build, access.BASIC)[0]
    for caller in (
        joule_mcp.Caller(claims=TOKENS["basic"], principal="u-1", jwt=None, tier="basic"),
        joule_mcp.Caller(claims=TOKENS["basic"], principal=None, jwt="basic", tier="basic"),
    ):
        result = await joule_mcp_ask.ask(build, offer, caller, {"question": "q"})
        assert result.root.isError
        assert result.root.content[0].text == joule_mcp_ask.USER_REQUIRED
    assert build.specialists["Alpha"].seen == []
    assert build.in_flight.value == 0


# --------------------------------------------------------------------------
# Conversations
# --------------------------------------------------------------------------
async def test_new_conversation_id_and_shared_history(validator, build):
    first = _payload(await _ask("basic", "ask_alpha_one", {"question": "one"}))
    cid = first["conversation_id"]
    assert cid and joule_mcp_ask.CONVERSATION_ID_RE.fullmatch(cid)
    second = _payload(await _ask("basic", "ask_alpha_one",
                                 {"question": "two", "conversation_id": cid}))
    assert second["conversation_id"] == cid
    assert second["answer"] == "answer to two after 2"
    assert build.specialists["Alpha"].seen[1]["history"] == ["one", first["answer"]]


async def test_sent_conversation_id_is_kept(validator, build):
    body = _payload(await _ask("basic", "ask_alpha_one",
                               {"question": "one", "conversation_id": "my-conv_1"}))
    assert body["conversation_id"] == "my-conv_1"


async def test_another_users_conversation_id_never_reaches_the_history(validator, build):
    await _ask("basic", "ask_alpha_one", {"question": "one", "conversation_id": "c1"})
    await _ask("dev", "ask_alpha_one", {"question": "two", "conversation_id": "c1"})
    seen = build.specialists["Alpha"].seen
    assert seen[1]["history"] == []


async def test_history_is_per_agent(validator, build):
    await _ask("dev", "ask_alpha_one", {"question": "one", "conversation_id": "c1"})
    await _ask("dev", "ask_beta", {"question": "two", "conversation_id": "c1"})
    assert build.specialists["Beta"].seen[0]["history"] == []


@pytest.mark.parametrize("bad", ["", "a" * 65, "has space", "x/y", "ü", 5],
                         ids=["empty", "too-long", "space", "slash", "non-ascii", "int"])
async def test_bad_conversation_id_names_the_argument_only(validator, build, bad):
    result = await _ask("basic", "ask_alpha_one",
                        {"question": "q", "conversation_id": bad})
    assert result.isError
    assert result.content[0].text == joule_mcp_ask.invalid_argument("conversation_id")
    assert build.specialists["Alpha"].seen == []


# --------------------------------------------------------------------------
# Refusals
# --------------------------------------------------------------------------
@pytest.mark.parametrize("question", ["", "   ", "q" * 20001, 7],
                         ids=["empty", "blank", "too-long", "not-a-string"])
async def test_bad_question_names_the_argument(validator, build, question):
    result = await _ask("basic", "ask_alpha_one", {"question": question})
    assert result.isError
    assert result.content[0].text == joule_mcp_ask.invalid_argument("question")
    assert build.specialists["Alpha"].seen == []


async def test_missing_question_and_unknown_argument(validator, build):
    async def fn(session):
        return [await _call(session, "ask_alpha_one", {}),
                await _call(session, "ask_alpha_one", {"question": "q", "zz<secret>": 1})]

    async with joule_mcp.running():
        missing, extra = await _with_session("basic", fn)
    assert missing.content[0].text == joule_mcp_ask.invalid_argument("question")
    assert extra.isError and extra.content[0].text == joule_mcp_ask.UNKNOWN_ARGUMENT
    assert "secret" not in extra.content[0].text


async def test_question_of_20000_characters_is_accepted(validator, build):
    result = await _ask("basic", "ask_alpha_one", {"question": "q" * 20000})
    assert not result.isError


async def test_answer_over_the_cap_is_result_too_large(validator, build):
    build.specialists["Alpha"].answer = lambda q, h: "x" * 60_001
    result = await _ask("basic", "ask_alpha_one", {"question": "q"})
    assert result.isError
    assert result.content[0].text == joule_mcp_ask.RESULT_TOO_LARGE
    assert "xxxx" not in result.content[0].text


async def test_failed_run_answers_class_and_fixed_sentence(validator, build, caplog):
    caplog.set_level(logging.DEBUG)
    build.specialists["Alpha"].fail = ValueError(SECRET_TEXT)
    result = await _ask("basic", "ask_alpha_one", {"question": "q"})
    assert result.isError
    assert result.content[0].text == joule_mcp_ask.run_failed("ValueError")
    assert "secret-exception-text" not in result.content[0].text
    assert "secret-exception-text" not in caplog.text
    assert build.in_flight.value == 0


async def test_agent_switched_off_between_list_and_call(validator, build, monkeypatch):
    async def fn(session):
        names = [t.name for t in (await session.list_tools()).tools]
        assert "ask_alpha_one" in names
        # A reload removes the agent before the call arrives.
        build.joule_agents.pop("alpha-one")
        return await _call(session, "ask_alpha_one", {"question": "q"})

    async with joule_mcp.running():
        result = await _with_session("basic", fn)
    assert result.isError
    assert result.content[0].text == joule_mcp.UNKNOWN_TOOL
    assert build.specialists["Alpha"].seen == []


async def test_offered_but_not_built_is_unknown_tool(validator, build):
    del build.specialists["Alpha"]
    result = await _ask("basic", "ask_alpha_one", {"question": "q"})
    assert result.isError
    assert result.content[0].text == joule_mcp.UNKNOWN_TOOL


async def test_hidden_tier_agent_is_unknown_tool(validator, build):
    result = await _ask("basic", "ask_beta", {"question": "q"})
    assert result.isError
    assert result.content[0].text == joule_mcp.UNKNOWN_TOOL
    assert build.specialists["Beta"].seen == []


# --------------------------------------------------------------------------
# What the client receives stays within the cap
# --------------------------------------------------------------------------
def _received_chars(result) -> int:
    total = sum(len(c.text) for c in result.content if c.type == "text")
    if result.structuredContent is not None:
        total += len(json.dumps(result.structuredContent, ensure_ascii=False))
    return total


async def test_an_answer_near_the_cap_is_received_once(validator, build):
    build.specialists["Alpha"].answer = lambda q, h: "x" * 59_000
    result = await _ask("basic", "ask_alpha_one", {"question": "q"})
    assert not result.isError
    assert _received_chars(result) <= joule_mcp_ask.MAX_RESULT_CHARS


async def test_non_ascii_answer_is_measured_as_sent(validator, build):
    # 40,000 characters that json.dumps would escape six-fold: the text the
    # client receives must stay within the cap (here: sent unescaped).
    build.specialists["Alpha"].answer = lambda q, h: "é" * 40_000
    result = await _ask("basic", "ask_alpha_one", {"question": "q"})
    assert not result.isError
    assert _received_chars(result) <= joule_mcp_ask.MAX_RESULT_CHARS
    assert _payload(result)["answer"] == "é" * 40_000


async def test_escaped_answer_over_the_cap_is_refused(validator, build):
    # 40,000 quotes are 80,000 characters once escaped in the JSON text.
    build.specialists["Alpha"].answer = lambda q, h: '"' * 40_000
    result = await _ask("basic", "ask_alpha_one", {"question": "q"})
    assert result.isError
    assert result.content[0].text == joule_mcp_ask.RESULT_TOO_LARGE


# --------------------------------------------------------------------------
# The stored history is capped
# --------------------------------------------------------------------------
from pydantic_ai.messages import (  # noqa: E402
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)


def _turn(n: int) -> list[Any]:
    """One turn of four messages: prompt, tool call, tool return, answer."""
    return [
        ModelRequest(parts=[UserPromptPart(content=f"q{n}")]),
        ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id=f"c{n}")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="t", content="r", tool_call_id=f"c{n}")]),
        ModelResponse(parts=[TextPart(content=f"a{n}")]),
    ]


def _is_turn_start(message: Any) -> bool:
    return isinstance(message, ModelRequest) and any(
        isinstance(p, UserPromptPart) for p in message.parts)


def test_trim_history_keeps_whole_turns_within_the_cap():
    history = [m for n in range(15) for m in _turn(n)]  # 60 messages
    kept = joule_mcp_ask.trim_history(history)
    assert len(kept) <= joule_mcp_ask.MAX_HISTORY_MESSAGES
    assert _is_turn_start(kept[0])
    assert kept == history[-40:]  # 10 whole turns of 4


def test_trim_history_never_splits_a_tool_call():
    history = [m for n in range(14) for m in _turn(n)]  # 56: the cut falls mid-turn
    history = [history[0]] + history  # 57, so the last 40 start mid-turn
    kept = joule_mcp_ask.trim_history(history)
    assert len(kept) <= 40
    assert _is_turn_start(kept[0])


def test_trim_history_short_history_unchanged():
    history = [m for n in range(3) for m in _turn(n)]
    assert joule_mcp_ask.trim_history(history) == history


def test_trim_history_one_long_turn_keeps_that_turn():
    # A single turn longer than the cap: kept from its prompt (the run's
    # own request limit bounds it), never cut inside it.
    turn = [ModelRequest(parts=[UserPromptPart(content="q")])]
    for n in range(30):
        turn += _turn(n)[1:3]
    turn.append(ModelResponse(parts=[TextPart(content="a")]))
    history = _turn(99) + turn
    kept = joule_mcp_ask.trim_history(history)
    assert kept == turn


async def test_stored_history_is_capped(validator, build):
    agent = build.specialists["Alpha"]

    async def run(prompt, *, message_history=None, usage_limits=None, **kw):
        history = list(message_history or [])
        return _Result("ok", history + _turn(len(history)))

    agent.run = run
    cid = None
    for i in range(15):
        args = {"question": f"q{i}"} | ({"conversation_id": cid} if cid else {})
        cid = _payload(await _ask("basic", "ask_alpha_one", args))["conversation_id"]
    principal = auth._principal_claim(TOKENS["basic"])
    stored = await joule_mcp_ask.store.get_history(principal, f"alpha-one/{cid}")
    assert 0 < len(stored) <= joule_mcp_ask.MAX_HISTORY_MESSAGES
    assert _is_turn_start(stored[0])


# --------------------------------------------------------------------------
# The private A2A store this module borrows is pinned
# --------------------------------------------------------------------------
def test_conversation_store_import_is_pinned():
    import inspect

    from agents import a2a

    # A rename in agents/a2a.py must fail here, not at the app's import.
    assert joule_mcp_ask._ConversationStore is a2a._ConversationStore
    assert isinstance(joule_mcp_ask.store, a2a._ConversationStore)
    pinned = {
        "get_history": ["self", "principal", "context_id"],
        "set_history": ["self", "principal", "context_id", "history"],
    }
    for name, params in pinned.items():
        method = getattr(a2a._ConversationStore, name)
        assert inspect.iscoroutinefunction(method), name
        assert list(inspect.signature(method).parameters) == params, name
    # The module uses no other method of the store.
    src = inspect.getsource(joule_mcp_ask)
    used = set(re.findall(r"\bstore\.([A-Za-z_]+)\(", src))
    assert used <= set(pinned), used


# --------------------------------------------------------------------------
# The run's own deadline
# --------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    (None, 300.0), ("", 300.0), ("120", 120.0), ("5", 10.0), ("0", 10.0),
    ("-3", 10.0), ("99999", 3600.0), ("3600", 3600.0),
])
def test_run_timeout_from_the_environment(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("JOULE_MCP_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("JOULE_MCP_TIMEOUT_SECONDS", raw)
    assert joule_mcp_ask.run_timeout_seconds() == expected


def test_run_timeout_not_an_integer_warns_without_the_value(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("JOULE_MCP_TIMEOUT_SECONDS", "abc-secret-xyz")
    assert joule_mcp_ask.run_timeout_seconds() == 300.0
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "JOULE_MCP_TIMEOUT_SECONDS" in warnings[0].getMessage()
    assert "abc-secret-xyz" not in caplog.text


async def test_run_over_the_deadline_is_a_timeout(validator, build, monkeypatch):
    monkeypatch.setattr(joule_mcp_ask, "run_timeout_seconds", lambda: 0.05)
    agent = build.specialists["Alpha"]
    agent.gate = asyncio.Event()
    agent.expect = 99  # never set: the run hangs until our deadline
    offer = joule_mcp.offered(build, access.BASIC)[0]
    caller = joule_mcp.Caller(claims=TOKENS["basic"], principal="u-1",
                              jwt="basic", tier="basic")
    before = (auth.current_jwt.get(), auth.current_principal.get(),
              auth.current_claims.get(), access.current_access.get())
    result = await joule_mcp_ask.ask(build, offer, caller, {"question": "q"})
    assert result.root.isError
    assert result.root.content[0].text == joule_mcp_ask.RUN_TIMEOUT
    assert result.root.content[0].text.startswith("timeout:")
    assert (auth.current_jwt.get(), auth.current_principal.get(),
            auth.current_claims.get(), access.current_access.get()) == before
    assert build.in_flight.value == 0
    # Nothing stored for a turn the caller never saw.
    assert joule_mcp_ask.store._contexts == {}


async def test_a_tools_own_timeout_is_not_ours(validator, build, monkeypatch):
    monkeypatch.setattr(joule_mcp_ask, "run_timeout_seconds", lambda: 30)
    build.specialists["Alpha"].fail = TimeoutError()
    result = await _ask("basic", "ask_alpha_one", {"question": "q"})
    assert result.isError
    assert result.content[0].text == joule_mcp_ask.run_failed("TimeoutError")
