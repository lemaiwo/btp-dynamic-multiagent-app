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
    assert result.structuredContent == body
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
