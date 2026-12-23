"""Web chat routines that run: the scheduler loop, one routine run and
``POST /chat/api/my/routines/{id}/run`` (``agents/webchat/routine_runner.py``).

The orchestrator is a real pydantic-ai ``Agent`` on a streaming
``FunctionModel`` set on ``run.registry`` (as ``tests/test_webchat_api.py``
does), so a routine runs the very turn code of ``POST .../messages``. The
model records the identity it runs under: the design's rule is principal =
the owner, no bearer token, no claims, tier basic, not interactive.

Run:  .venv/bin/python -m pytest tests/test_webchat_routine_runner.py -q
"""

from __future__ import annotations

import asyncio
import os
import sys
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
from pydantic_ai.models.function import FunctionModel  # noqa: E402

from agents import auth  # noqa: E402
from agents.access import effective_tier  # noqa: E402
from agents.auth import current_claims, current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConversation,
    ChatFile,
    ChatMemoryNote,
    ChatMessage,
    ChatRoutine,
    ChatUserSettings,
    SessionLocal,
    init_db,
)
from agents.progress import is_interactive  # noqa: E402
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import my_routes, routes, run  # noqa: E402
from agents.webchat import routine_runner as runner  # noqa: E402
from agents.webchat import routine_store as rs  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"
URL = "/chat/api/my/routines"
SECRET = "S3cr3t-value-xyz"
DEV_CLAIMS = {"scope": ["app.developer", "app.admin"], "user_name": ALICE}


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------
def bound_app() -> Any:
    inner = FastAPI()
    inner.include_router(routes.router)
    inner.include_router(my_routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        user = dict(scope["headers"]).get(b"x-test-user", ALICE.encode()).decode()
        p = current_principal.set(user)
        j = current_jwt.set(f"jwt-of-{user}-{SECRET}")
        c = current_claims.set(dict(DEV_CLAIMS, user_name=user))
        try:
            await inner(scope, receive, send)
        finally:
            current_principal.reset(p)
            current_jwt.reset(j)
            current_claims.reset(c)

    return asgi


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=bound_app()),
                           base_url="http://test") as c:
        yield c


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatRoutine, ChatFile, ChatMessage, ChatConversation, AgentConfig,
                      ChatMemoryNote, ChatUserSettings):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch, real_agents_and_mcp):
    # real_agents_and_mcp: script-style suites stub pydantic-ai's Agent at
    # import; every test here runs a real one.
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_ROUTINES", raising=False)
    monkeypatch.delenv("CHAT_MEMORY", raising=False)
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a,model-b")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run.catalog, "default_name", lambda: "default-model")
    monkeypatch.setattr(run, "HEARTBEAT_QUIET_SECONDS", 3600.0)
    await init_db()
    await wipe()
    yield
    await runner.stop()
    await run.cancel_all_chat_runs()
    run._turns.clear()
    await wipe()
    auth._validator, auth._validator_checked = saved


class Script:
    """A streaming FunctionModel script that records who it runs as."""

    def __init__(self) -> None:
        self.identity: list[dict[str, Any]] = []
        self.prompts: list[str] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def _note(self, messages) -> None:
        self.identity.append({
            "jwt": current_jwt.get(),
            "principal": current_principal.get(),
            "claims": current_claims.get(),
            "tier": effective_tier(),
            "interactive": is_interactive(),
        })
        content = messages[-1].parts[-1].content
        if not isinstance(content, str):
            content = "".join(c for c in content if isinstance(c, str))
        self.prompts.append(content)

    async def text(self, messages, info):
        self._note(messages)
        yield "The news: all quiet."

    async def blocks(self, messages, info):
        self._note(messages)
        yield "partial "
        self.started.set()
        await self.release.wait()
        yield "rest"

    async def fails(self, messages, info):
        self._note(messages)
        raise RuntimeError(f"backend refused https://user:{SECRET}@host.example/x")
        yield ""  # pragma: no cover


def use_model(monkeypatch, stream) -> Agent:
    agent = Agent(FunctionModel(stream_function=stream, model_name="orchestrator-model"))
    monkeypatch.setattr(run, "registry", SimpleNamespace(orchestrator=agent, loaded=True))
    return agent


NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)


async def make_routine(principal: str = ALICE, *, name: str = "Morning report",
                       agent_ref: str | None = None, prompt: str = "Summarise the news.",
                       next_run_at: datetime | None = NOW - timedelta(minutes=5),
                       failures: int = 0, enabled: int = 1, last_status: str | None = None,
                       last_run_at: datetime | None = None) -> str:
    async with SessionLocal() as s:
        row = ChatRoutine(principal=principal, name=name, name_key=name.casefold(),
                          agent_ref=agent_ref, prompt=prompt, kind="daily", weekday=None,
                          minute_of_day=8 * 60 + 55, enabled=enabled, next_run_at=next_run_at,
                          failures=failures, last_status=last_status, last_run_at=last_run_at)
        s.add(row)
        await s.commit()
        return row.id


async def routine_row(rid: str) -> ChatRoutine:
    async with SessionLocal() as s:
        return await s.get(ChatRoutine, rid)


async def settle() -> None:
    """Wait for every routine run this module started."""
    while runner._tasks:
        await asyncio.gather(*list(runner._tasks), return_exceptions=True)
    await asyncio.sleep(0)


async def messages_of(cid: str) -> list[ChatMessage]:
    async with SessionLocal() as s:
        return list((await s.execute(
            select(ChatMessage).where(ChatMessage.conversation_id == cid)
            .order_by(ChatMessage.position)
        )).scalars().all())


def as_aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# A scheduled run
# ---------------------------------------------------------------------------
async def test_a_due_routine_runs_once_into_a_new_conversation(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.text)
    rid = await make_routine()

    started = await runner.tick(NOW)
    assert len(started) == 1
    assert await runner.tick(NOW) == []  # claimed: not due again
    await settle()

    row = await routine_row(rid)
    assert row.last_status == "completed" and row.last_error is None
    assert row.failures == 0
    assert as_aware(row.next_run_at) == datetime(2026, 12, 20, 8, 55, tzinfo=timezone.utc)
    async with SessionLocal() as s:
        conv = await s.get(ChatConversation, row.last_conversation_id)
    assert conv.principal == ALICE
    assert conv.access == "basic" and conv.agent_ref is None
    assert conv.status == "idle"
    assert conv.title.startswith("Morning report · ") and conv.title.endswith(" UTC")
    msgs = await messages_of(conv.id)
    assert [(m.role, m.status) for m in msgs] == [("user", "done"), ("assistant", "done")]
    assert msgs[0].content == "Summarise the news."
    assert msgs[1].content == "The news: all quiet."
    assert msgs[1].model_json  # stored like any turn: the next turn's history
    # A routine's turn has the owner's memory: its index comes before the
    # prompt (agents/webchat/memory_tools.py).
    [prompt] = script.prompts
    assert prompt.startswith("<memory-index>")
    assert prompt.endswith("</memory-index>Summarise the news.")


async def test_the_run_has_no_token_no_claims_tier_basic_and_is_not_interactive(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.text)
    await make_routine()
    # Whatever the caller of tick holds must not reach the run.
    j = current_jwt.set(f"leaked-{SECRET}")
    c = current_claims.set(dict(DEV_CLAIMS))
    p = current_principal.set(BOB)
    try:
        await runner.tick(NOW)
        await settle()
    finally:
        current_jwt.reset(j)
        current_claims.reset(c)
        current_principal.reset(p)
    assert script.identity == [{"jwt": None, "principal": ALICE, "claims": None,
                                "tier": "basic", "interactive": False}]


async def test_a_routine_due_while_the_app_was_down_runs_once(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.text)
    rid = await make_routine(next_run_at=NOW - timedelta(days=3))
    assert len(await runner.tick(NOW)) == 1
    await settle()
    assert await runner.tick(NOW) == []
    assert len(script.identity) == 1
    assert as_aware((await routine_row(rid)).next_run_at) > NOW


async def test_two_claimers_one_wins(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.text)
    await make_routine()
    first, second = await asyncio.gather(runner.tick(NOW), runner.tick(NOW))
    assert len(first) + len(second) == 1
    await settle()
    assert len(script.identity) == 1


async def test_at_most_two_routines_run_at_a_time(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.blocks)
    for i in range(3):
        await make_routine(name=f"Routine {i}")
    assert len(await runner.tick(NOW)) == 3
    for _ in range(100):
        if len(script.identity) >= 2:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    assert len(script.identity) == 2
    script.release.set()
    await settle()
    assert len(script.identity) == 3


async def _queued_routine() -> str:
    """The routine whose run waits for a slot: the one without a conversation."""
    async with SessionLocal() as s:
        titles = [c.title for c in (await s.execute(select(ChatConversation))).scalars()]
        rows = list((await s.execute(select(ChatRoutine))).scalars())
    waiting = [r.id for r in rows if not any(t.startswith(f"{r.name} · ") for t in titles)]
    assert len(waiting) == 1
    return waiting[0]


async def _age(rid: str, seconds: float) -> datetime:
    """Set last_run_at (and next_run_at) ``seconds`` back, as a long queue would."""
    old = rs.utcnow() - timedelta(seconds=seconds)
    async with SessionLocal() as s:
        row = await s.get(ChatRoutine, rid)
        row.last_run_at = old
        row.next_run_at = old
        await s.commit()
    return old


async def _wait_for(predicate, tries: int = 300) -> None:
    for _ in range(tries):
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_a_queued_routine_is_never_claimed_a_second_time(monkeypatch, client):
    # A burst: two run, the third waits for a slot longer than the stale age.
    script = Script()
    use_model(monkeypatch, script.blocks)
    for i in range(3):
        await make_routine(name=f"Routine {i}")
    assert len(await runner.tick(NOW)) == 3

    async def two_running() -> bool:
        return len(script.identity) == 2

    await _wait_for(two_running)
    queued = await _queued_routine()
    aged = await _age(queued, 1000)
    assert runner.holds(queued)

    r = await client.post(f"{URL}/{queued}/run")
    assert r.status_code == 409
    assert await runner.tick(rs.utcnow()) == []

    script.release.set()
    await settle()
    assert len(script.identity) == 3
    row = await routine_row(queued)
    assert row.last_status == "completed"
    # Restamped when the run left the queue.
    assert as_aware(row.last_run_at) > as_aware(aged) + timedelta(seconds=900)
    assert not runner.holds(queued)


async def test_a_queued_routine_keeps_its_claim_fresh(monkeypatch):
    # Another app instance judges the row by last_run_at alone: while a run
    # waits for a slot, the stamp is renewed.
    script = Script()
    use_model(monkeypatch, script.blocks)
    monkeypatch.setattr(runner, "QUEUE_STAMP_SECONDS", 0.05)
    for i in range(3):
        await make_routine(name=f"Routine {i}")
    await runner.tick(NOW)

    async def two_running() -> bool:
        return len(script.identity) == 2

    await _wait_for(two_running)
    queued = await _queued_routine()
    aged = await _age(queued, 1000)

    async def restamped() -> bool:
        return as_aware((await routine_row(queued)).last_run_at) > as_aware(aged)

    await _wait_for(restamped)
    async with SessionLocal() as s:
        assert not await rs.claim_now(s, ALICE, queued, rs.utcnow())
    script.release.set()
    await settle()
    assert len(script.identity) == 3


@pytest.mark.parametrize("step", ["claim_run", "prepare_turn"])
async def test_a_failure_before_the_turn_leaves_no_empty_conversation(monkeypatch, step):
    use_model(monkeypatch, Script().text)
    if step == "claim_run":
        async def refuse(*_a, **_k):
            return False

        monkeypatch.setattr(runner.store, "claim_run", refuse)
    else:
        async def boom(*_a, **_k):
            raise RuntimeError(f"database said {SECRET}")

        monkeypatch.setattr(runner.run, "prepare_turn", boom)
    rid = await make_routine()
    await runner.tick(NOW)
    await settle()
    row = await routine_row(rid)
    assert (row.last_status, row.last_error, row.failures) == ("failed", "run_failed", 1)
    assert row.last_conversation_id is None
    async with SessionLocal() as s:
        assert (await s.execute(select(ChatConversation))).scalars().all() == []
        assert (await s.execute(select(ChatMessage))).scalars().all() == []


async def test_a_routine_deleted_after_its_claim_does_not_run(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.text)
    rid = await make_routine()
    async with SessionLocal() as s:
        assert await rs.claim_now(s, ALICE, rid, rs.utcnow())
        assert await rs.delete_routine(s, ALICE, rid)
    runner.spawn(rid)
    await settle()
    assert script.identity == []
    async with SessionLocal() as s:
        assert (await s.execute(select(ChatConversation))).scalars().all() == []
        assert await s.get(ChatRoutine, rid) is None


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------
async def test_an_advanced_agent_fails_the_run_with_agent_unavailable(monkeypatch):
    use_model(monkeypatch, Script().text)
    async with SessionLocal() as s:
        s.add(AgentConfig(name="dev-agent", description="Dev.", instructions="x",
                          mcp_url="https://mcp.example/mcp", enabled=1, expose_chat=1,
                          tier="advanced"))
        await s.commit()
    rid = await make_routine(agent_ref="admin:dev-agent")
    await runner.tick(NOW)
    await settle()
    row = await routine_row(rid)
    assert row.last_status == "failed" and row.last_error == "agent_unavailable"
    assert row.failures == 1
    msgs = await messages_of(row.last_conversation_id)
    assert msgs[-1].role == "assistant" and msgs[-1].status == "failed"


async def test_a_failed_turn_is_run_failed_and_five_in_a_row_switch_it_off(monkeypatch):
    use_model(monkeypatch, Script().fails)
    rid = await make_routine(failures=3)
    await runner.tick(NOW)
    await settle()
    row = await routine_row(rid)
    assert (row.last_status, row.last_error, row.failures, row.enabled) == (
        "failed", "run_failed", 4, 1)
    assert SECRET not in (row.last_error or "")

    # The fifth failure in a row (Run now takes the same path).
    async with SessionLocal() as s:
        assert await rs.claim_now(s, ALICE, rid, rs.utcnow())
    runner.spawn(rid)
    await settle()
    row = await routine_row(rid)
    assert (row.last_status, row.enabled, row.failures) == ("disabled", 0, 5)
    assert row.next_run_at is None


async def test_the_timeout_cancels_the_turn_and_fails_the_routine(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.blocks)
    monkeypatch.setattr(runner, "TURN_SECONDS", 0.3)
    rid = await make_routine()
    await runner.tick(NOW)
    await settle()
    row = await routine_row(rid)
    assert (row.last_status, row.last_error, row.failures) == ("failed", "timeout", 1)
    msgs = await messages_of(row.last_conversation_id)
    assert msgs[-1].status == "canceled"
    assert msgs[-1].content == "partial "
    async with SessionLocal() as s:
        conv = await s.get(ChatConversation, row.last_conversation_id)
    assert conv.status == "idle"


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------
async def test_start_sweeps_rows_left_running(monkeypatch):
    monkeypatch.setattr(runner, "POLL_SECONDS", 3600.0)
    rid = await make_routine(next_run_at=NOW + timedelta(days=1), last_status="running",
                             last_run_at=NOW)
    assert await runner.start() is True
    await runner.stop()
    row = await routine_row(rid)
    assert (row.last_status, row.last_error, row.failures) == ("failed", "interrupted", 0)


async def test_shutdown_cancels_a_running_routine(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.blocks)
    rid = await make_routine(failures=2)
    await runner.tick(NOW)
    await asyncio.wait_for(script.started.wait(), 5)
    await runner.stop()
    assert not runner._tasks
    row = await routine_row(rid)
    assert (row.last_status, row.failures) == ("canceled", 2)
    msgs = await messages_of(row.last_conversation_id)
    assert msgs[-1].status == "canceled"


async def test_the_loop_survives_an_iteration_that_raises(monkeypatch):
    script = Script()
    use_model(monkeypatch, script.text)
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    rid = await make_routine(next_run_at=rs.utcnow() - timedelta(minutes=1))
    real = rs.list_due
    calls = {"n": 0}

    async def flaky(session, now, limit=20):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError(f"database said {SECRET}")
        return await real(session, now, limit)

    monkeypatch.setattr(rs, "list_due", flaky)
    assert await runner.start()
    for _ in range(300):
        if (await routine_row(rid)).last_status == "completed":
            break
        await asyncio.sleep(0.02)
    await runner.stop()
    assert calls["n"] >= 2
    assert (await routine_row(rid)).last_status == "completed"


async def test_switched_off_nothing_starts_and_run_now_is_404(monkeypatch, client):
    monkeypatch.setenv("CHAT_ROUTINES", "0")
    rid = await make_routine(last_status="running", last_run_at=NOW)
    assert await runner.start() is False
    assert runner._loop_task is None
    assert (await routine_row(rid)).last_status == "running"  # no sweep either
    r = await client.post(f"{URL}/{rid}/run")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Run now
# ---------------------------------------------------------------------------
async def test_run_now_runs_without_the_callers_token_or_claims(monkeypatch, client):
    script = Script()
    use_model(monkeypatch, script.text)
    rid = await make_routine(next_run_at=NOW + timedelta(days=1))
    r = await client.post(f"{URL}/{rid}/run")
    assert r.status_code == 202, r.text
    assert r.json() == {"started": True}
    await settle()
    assert script.identity == [{"jwt": None, "principal": ALICE, "claims": None,
                                "tier": "basic", "interactive": False}]
    row = await routine_row(rid)
    assert row.last_status == "completed" and row.last_conversation_id
    # Run now does not move the schedule.
    assert as_aware(row.next_run_at) == NOW + timedelta(days=1)


async def test_run_now_while_it_runs_is_409(monkeypatch, client):
    use_model(monkeypatch, Script().text)
    rid = await make_routine(last_status="running", last_run_at=rs.utcnow())
    r = await client.post(f"{URL}/{rid}/run")
    assert r.status_code == 409
    assert r.json() == {"detail": "The routine is running"}
    assert not runner._tasks


async def test_run_now_twice_the_second_is_409(monkeypatch, client):
    script = Script()
    use_model(monkeypatch, script.blocks)
    rid = await make_routine(next_run_at=NOW + timedelta(days=1))
    assert (await client.post(f"{URL}/{rid}/run")).status_code == 202
    await asyncio.wait_for(script.started.wait(), 5)
    assert (await client.post(f"{URL}/{rid}/run")).status_code == 409
    script.release.set()
    await settle()
    assert len(script.identity) == 1


async def test_run_now_of_another_users_routine_is_404(monkeypatch, client):
    use_model(monkeypatch, Script().text)
    rid = await make_routine(principal=BOB)
    r = await client.post(f"{URL}/{rid}/run")
    assert r.status_code == 404
    assert r.json() == {"detail": "No such routine"}
    assert (await routine_row(rid)).last_status is None


# ---------------------------------------------------------------------------
# The app's lifespan
# ---------------------------------------------------------------------------
async def test_the_lifespan_starts_and_stops_the_scheduler(monkeypatch):
    import app as app_module

    calls: list[str] = []

    async def fake_start() -> bool:
        calls.append("start")
        return True

    async def fake_stop() -> None:
        calls.append("stop")

    async def noop(*_a, **_k):
        return None

    async def chat_cancel() -> None:
        calls.append("chat-cancel")

    monkeypatch.setattr(app_module.routine_runner, "start", fake_start)
    monkeypatch.setattr(app_module.routine_runner, "stop", fake_stop)
    monkeypatch.setattr(app_module.webchat_run, "cancel_all_chat_runs", chat_cancel)
    monkeypatch.setattr(app_module.registry, "reload", noop)
    monkeypatch.setattr(app_module.dynamic_chat_app, "refresh", lambda: None)
    monkeypatch.setattr(app_module, "seed_from_file_if_empty", noop)
    monkeypatch.setattr(app_module, "ensure_ide_seed", noop)
    monkeypatch.setattr(app_module, "DB_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(app_module, "TOKEN_KEEPWARM_SECONDS", 0)
    async with app_module.lifespan(app_module.app):
        assert calls == ["start"]
    # Routines are stopped before the chat turns are cancelled, so each
    # routine records its own outcome.
    assert calls == ["start", "stop", "chat-cancel"]
