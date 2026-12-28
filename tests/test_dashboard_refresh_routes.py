"""The refresh orchestration of saved dashboards: ``POST .../{id}/refresh``,
``GET .../{id}/status``, the slots, the task set, the cancel of ``DELETE``,
``cancel_all`` at shutdown, the startup sweep and the retention pass
(``agents/webchat/dashboard_refresh.py``, ``agents/webchat/dashboard_routes.py``,
``app.py``).

The routers run on a bare app behind an ASGI wrapper that binds the principal
(``x-test-user``), a JWT of that user and, with the ``roles`` fixture, the
claims of a role (``x-test-role``), as ``tests/test_dashboard_routes.py``
does. A real refresh runs a pydantic-ai ``Agent`` on a ``FunctionModel`` in a
stand-in registry build; the slot tests replace ``run_refresh`` with a gate.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_dashboard_refresh_routes.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo, FunctionModel  # noqa: E402
from pydantic_ai.toolsets import FunctionToolset  # noqa: E402

from agents import auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.db import AgentConfig, ModelUsage, SessionLocal, init_db  # noqa: E402
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import dashboard_layout as dl  # noqa: E402
from agents.webchat import dashboard_refresh as drr  # noqa: E402
from agents.webchat import dashboard_store as ds  # noqa: E402
from agents.webchat import my_routes, routes, run, store  # noqa: E402
from agents.webchat.dashboard_models import ChatDashboard, ChatDashboardSnapshot  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
URL = "/chat/api/my/dashboards"

NOT_FOUND = "No such dashboard"
ADVANCED_ONLY = "Advanced access needs the developer role"
TOO_MANY = "Too many refreshes are running: try again in a moment"
ALREADY = "A refresh is already running"
UNREADABLE = "This dashboard cannot be shown in this version."

CONTRACT = {
    "type": "object", "additionalProperties": False, "required": ["total"],
    "properties": {"total": {"type": "number"}},
}
LAYOUT = {"version": 2, "title": "Totals", "widgets": [
    {"id": "w0", "type": "kpi", "title": "Total", "value": "total"}]}
FIRST = {"total": 1}
GOOD = {"total": 42}


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------
class FakeValidator:
    xsappname = "app!t1"

    def has_scope(self, payload, scope):
        scopes = payload.get("scope") or []
        return f"{self.xsappname}.{scope}" in scopes or scope in scopes


ROLES = {
    "user": {"user_name": "u", "scope": ["app!t1.user"]},
    "developer": {"user_name": "d", "scope": ["app!t1.user", "app!t1.developer"]},
}
DEV = {"headers": {"x-test-role": "developer"}}


def as_user(user: str) -> dict[str, dict[str, str]]:
    return {"headers": {"x-test-user": user}}


def app() -> Any:
    inner = FastAPI()
    inner.include_router(routes.router)
    inner.include_router(my_routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        headers = dict(scope["headers"])
        user = headers.get(b"x-test-user", ALICE.encode()).decode()
        role = headers.get(b"x-test-role", b"user").decode()
        p = current_principal.set(user)
        j = current_jwt.set(f"jwt-of-{user}")
        c = auth.current_claims.set(ROLES[role])
        try:
            await inner(scope, receive, send)
        finally:
            auth.current_claims.reset(c)
            current_principal.reset(p)
            current_jwt.reset(j)

    return asgi


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app()), base_url="http://test") as c:
        yield c


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatDashboardSnapshot, ChatDashboard, AgentConfig, ModelUsage):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_DASHBOARDS", raising=False)
    monkeypatch.delenv("CHAT_MEMORY", raising=False)
    await init_db()
    await wipe()
    yield
    await drr.cancel_all()
    assert drr.slots_in_use() == ({}, 0)
    await wipe()
    auth._validator, auth._validator_checked = saved


@pytest.fixture
def roles():
    """A validator, so the role of ``x-test-role`` counts (``user`` by default)."""
    auth._validator, auth._validator_checked = FakeValidator(), True


async def admin(name: str = "reader", *, tier: str = "basic") -> None:
    async with SessionLocal() as s:
        s.add(AgentConfig(name=name, description="Admin agent.", instructions="i",
                          mcp_url="https://mcp.example.com/mcp", auth_mode="none",
                          enabled=1, expose_chat=1, tier=tier, peers_json="[]"))
        await s.commit()


async def dashboard(principal: str = ALICE, *, access: str = "basic",
                    agent_ref: str = "admin:reader") -> str:
    async with SessionLocal() as s:
        row = await ds.create(
            s, principal, title="Totals", description=None, agent_ref=agent_ref,
            access=access, refresh_prompt="Count the open items.", contract=CONTRACT,
            layout=dl.layout_json(dl.validate_layout(LAYOUT, CONTRACT)),
            refresh_mode="manual", stale_after_minutes=60, source_conversation_id=None,
            first_data=FIRST)
        return row.id


async def row_of(did: str) -> ChatDashboard | None:
    async with SessionLocal() as s:
        return (await s.execute(select(ChatDashboard)
                                .where(ChatDashboard.id == did))).scalar_one_or_none()


async def snapshot_ids(did: str) -> list[str]:
    async with SessionLocal() as s:
        return list((await s.execute(
            select(ChatDashboardSnapshot.id).where(ChatDashboardSnapshot.dashboard_id == did)
        )).scalars())


def refused(res: Any, status: int, detail: str) -> None:
    assert res.status_code == status, res.text
    assert res.json() == {"detail": detail}


class Gate:
    """Stands in for ``run_refresh``: records its call and the identity of
    its context, waits until released (or cancelled), then answers."""

    def __init__(self, answer: str = "ok", raises: BaseException | None = None) -> None:
        self.release = asyncio.Event()
        self.calls: list[tuple[str, str, Any, str | None, str]] = []
        self.cancelled: list[str] = []
        self.answer = answer
        self.raises = raises

    async def __call__(self, did: str, run_id: str, claimed_at: Any) -> str:
        self.calls.append((did, run_id, claimed_at, current_jwt.get(), store.caller()))
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.append(did)
            raise
        if self.raises is not None:
            raise self.raises
        return self.answer


@pytest.fixture
def gate(monkeypatch) -> Gate:
    g = Gate()
    monkeypatch.setattr(drr, "run_refresh", g)
    return g


async def settle() -> None:
    """Let the started tasks take their first steps."""
    for _ in range(5):
        await asyncio.sleep(0)


# A real run: a FunctionModel agent in a stand-in registry build.
def install(monkeypatch, respond) -> SimpleNamespace:
    agent = Agent(FunctionModel(respond, model_name="model-a"), retries=3)
    counter = SimpleNamespace(value=0)
    build = SimpleNamespace(specialists={"reader": agent}, in_flight=counter,
                            shared_toolsets={})
    monkeypatch.setattr(run, "registry", SimpleNamespace(
        orchestrator=agent, loaded=True, build=build))
    return counter


def submit(data: dict[str, Any]) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart("submit_data", {"data": data},
                                             tool_call_id="s1")])


# ---------------------------------------------------------------------------
# The happy path, on a real run
# ---------------------------------------------------------------------------
async def test_202_then_refreshing_then_ok_with_the_new_snapshot(
        client, monkeypatch, real_agents_and_mcp):
    hold = asyncio.Event()

    async def respond(messages, info: AgentInfo) -> ModelResponse:
        await hold.wait()
        return submit(GOOD)

    counter = install(monkeypatch, respond)
    await admin()
    did = await dashboard()
    first = (await client.get(f"{URL}/{did}/status")).json()
    assert first["refreshing"] is False and first["last_refresh_status"] == "never"
    old = first["snapshot_id"]
    assert old is not None

    res = await client.post(f"{URL}/{did}/refresh")
    assert res.status_code == 202, res.text
    assert res.json() == {"refreshing": True}
    await settle()
    during = (await client.get(f"{URL}/{did}/status")).json()
    assert during == {"refreshing": True, "last_refreshed_at": None,
                      "last_refresh_status": "never", "last_refresh_error": None,
                      "snapshot_id": old}
    assert (await client.get(f"{URL}/{did}")).json()["refreshing"] is True

    hold.set()
    assert await drr.drain(5) == 0
    after = (await client.get(f"{URL}/{did}/status")).json()
    assert after["refreshing"] is False
    assert after["last_refresh_status"] == "ok" and after["last_refresh_error"] is None
    assert after["last_refreshed_at"] is not None
    assert after["snapshot_id"] not in (None, old)
    assert sorted(await snapshot_ids(did)) == sorted([old, after["snapshot_id"]])
    page = (await client.get(f"{URL}/{did}")).json()
    assert page["snapshot"]["id"] == after["snapshot_id"]
    assert page["snapshot"]["data"] == GOOD
    assert counter.value == 0
    assert drr.slots_in_use() == ({}, 0)


# ---------------------------------------------------------------------------
# The lock and the slots
# ---------------------------------------------------------------------------
async def test_a_second_post_is_409_and_gives_its_slot_back(client, gate):
    a, b, c = await dashboard(), await dashboard(), await dashboard()
    assert (await client.post(f"{URL}/{a}/refresh")).status_code == 202
    refused(await client.post(f"{URL}/{a}/refresh"), 409, ALREADY)
    assert drr.slots_in_use() == ({ALICE: 1}, 1)
    # The refused claim gave its slot back: a second refresh still fits.
    assert (await client.post(f"{URL}/{b}/refresh")).status_code == 202
    refused(await client.post(f"{URL}/{c}/refresh"), 429, TOO_MANY)
    assert drr.slots_in_use() == ({ALICE: 2}, 2)
    gate.release.set()
    assert await drr.drain(5) == 0
    assert drr.slots_in_use() == ({}, 0)
    assert len(gate.calls) == 2


async def test_the_third_of_one_user_is_429_until_one_ends(client, gate):
    ids = [await dashboard() for _ in range(3)]
    for did in ids[:2]:
        assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    refused(await client.post(f"{URL}/{ids[2]}/refresh"), 429, TOO_MANY)
    # The 429 took no lock: the row is still idle.
    assert (await row_of(ids[2])).refresh_status == "idle"
    # Another user is not held by Alice's slots.
    bob = await dashboard(BOB)
    assert (await client.post(f"{URL}/{bob}/refresh", **as_user(BOB))).status_code == 202
    gate.release.set()
    await drr.drain(5)
    async with SessionLocal() as s:  # the gate wrote nothing: free the locks
        await s.execute(update(ChatDashboard).values(refresh_status="idle",
                                                     refresh_started_at=None))
        await s.commit()
    gate.release = asyncio.Event()
    assert (await client.post(f"{URL}/{ids[2]}/refresh")).status_code == 202


async def test_the_fifth_of_the_instance_is_429(client, gate):
    for user in (ALICE, BOB):
        for _ in range(2):
            did = await dashboard(user)
            assert (await client.post(f"{URL}/{did}/refresh", **as_user(user))).status_code == 202
    carol = await dashboard(CAROL)
    refused(await client.post(f"{URL}/{carol}/refresh", **as_user(CAROL)), 429, TOO_MANY)
    assert drr.slots_in_use() == ({ALICE: 2, BOB: 2}, 4)
    assert (await row_of(carol)).refresh_status == "idle"
    gate.release.set()
    await drr.drain(5)
    assert drr.slots_in_use() == ({}, 0)


@pytest.mark.parametrize("outcome", ["answer", "failure", "exception"])
async def test_the_slots_come_back_whatever_the_run_answers(client, monkeypatch, outcome):
    g = Gate(answer="run_failed" if outcome == "failure" else "ok",
             raises=RuntimeError("boom") if outcome == "exception" else None)
    monkeypatch.setattr(drr, "run_refresh", g)
    did = await dashboard()
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    assert drr.slots_in_use() == ({ALICE: 1}, 1)
    g.release.set()
    await drr.drain(5)
    assert drr.slots_in_use() == ({}, 0)


async def test_the_slots_come_back_when_the_claim_fails(monkeypatch, gate):
    did = await dashboard()

    async def broken(*_a, **_k):
        raise RuntimeError("database gone")

    monkeypatch.setattr(ds, "claim_refresh", broken)
    with pytest.raises(RuntimeError):
        await drr.start(did, ALICE)
    assert drr.slots_in_use() == ({}, 0)
    assert gate.calls == []


async def test_the_slots_come_back_when_the_task_cannot_start(monkeypatch, gate):
    did = await dashboard()

    def no_task(coro):
        coro.close()
        raise RuntimeError("no task")

    monkeypatch.setattr(drr, "_spawn", no_task)
    with pytest.raises(RuntimeError):
        await drr.start(did, ALICE)
    assert drr.slots_in_use() == ({}, 0)
    # The claim it took is given back as a stopped refresh, not left running.
    row = await row_of(did)
    assert (row.refresh_status, row.last_refresh_error) == ("idle", "canceled")


async def test_a_timeout_gives_the_slots_back(client, monkeypatch, real_agents_and_mcp):
    async def respond(messages, info):
        await asyncio.sleep(10)
        return submit(GOOD)

    install(monkeypatch, respond)
    monkeypatch.setattr(drr, "REFRESH_SECONDS", 0.2)
    await admin()
    did = await dashboard()
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    await drr.drain(5)
    status = (await client.get(f"{URL}/{did}/status")).json()
    assert (status["refreshing"], status["last_refresh_status"],
            status["last_refresh_error"]) == (False, "failed", "timeout")
    assert drr.slots_in_use() == ({}, 0)


async def test_a_dead_lock_reads_not_refreshing_and_can_be_taken_over(client, gate):
    did = await dashboard()
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == did).values(
            refresh_status="running",
            refresh_started_at=datetime.now(timezone.utc) - timedelta(seconds=400)))
        await s.commit()
    assert (await client.get(f"{URL}/{did}/status")).json()["refreshing"] is False
    assert (await client.get(f"{URL}/{did}")).json()["refreshing"] is False
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    assert (await client.get(f"{URL}/{did}/status")).json()["refreshing"] is True


# ---------------------------------------------------------------------------
# Owner, tier, switch, unreadable rows
# ---------------------------------------------------------------------------
async def test_another_users_dashboard_is_404(client, gate):
    did = await dashboard()
    refused(await client.post(f"{URL}/{did}/refresh", **as_user(BOB)), 404, NOT_FOUND)
    refused(await client.get(f"{URL}/{did}/status", **as_user(BOB)), 404, NOT_FOUND)
    refused(await client.post(f"{URL}/not-an-id!/refresh"), 404, NOT_FOUND)
    refused(await client.get(f"{URL}/{'0' * 36}/status"), 404, NOT_FOUND)
    assert gate.calls == [] and drr.slots_in_use() == ({}, 0)
    # Bob cannot cancel Alice's refresh by deleting her id.
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    refused(await client.delete(f"{URL}/{did}", **as_user(BOB)), 404, NOT_FOUND)
    await settle()
    assert gate.cancelled == []


async def test_an_advanced_dashboard_needs_the_developer_role(client, gate, roles):
    did = await dashboard(access="advanced")
    refused(await client.post(f"{URL}/{did}/refresh"), 403, ADVANCED_ONLY)
    assert gate.calls == [] and drr.slots_in_use() == ({}, 0)
    assert (await row_of(did)).refresh_status == "idle"
    assert (await client.post(f"{URL}/{did}/refresh", **DEV)).status_code == 202


async def test_the_switch_off_is_404(client, gate, monkeypatch):
    did = await dashboard()
    monkeypatch.setenv("CHAT_DASHBOARDS", "0")
    refused(await client.post(f"{URL}/{did}/refresh"), 404, "Not Found")
    refused(await client.get(f"{URL}/{did}/status"), 404, "Not Found")
    assert gate.calls == []


async def test_an_unreadable_layout_is_not_refreshed_but_has_a_status(client, gate):
    did = await dashboard()
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == did)
                        .values(layout_json=json.dumps({"version": 3, "widgets": []})))
        await s.commit()
    refused(await client.post(f"{URL}/{did}/refresh"), 422, UNREADABLE)
    assert gate.calls == [] and drr.slots_in_use() == ({}, 0)
    status = await client.get(f"{URL}/{did}/status")
    assert status.status_code == 200
    assert status.json()["refreshing"] is False


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------
async def test_each_run_has_the_jwt_of_the_request_that_started_it(
        client, monkeypatch, real_agents_and_mcp):
    seen: list[tuple[str | None, str | None]] = []
    both = asyncio.Event()
    tools = FunctionToolset()

    @tools.tool_plain
    async def fetch() -> str:
        seen.append((current_jwt.get(), current_principal.get()))
        if len(seen) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)  # the two runs overlap
        return "42"

    async def respond(messages, info: AgentInfo) -> ModelResponse:
        if any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
            return submit(GOOD)
        return ModelResponse(parts=[ToolCallPart("fetch", {}, tool_call_id="t1")])

    agent = Agent(FunctionModel(respond, model_name="model-a"), retries=3, toolsets=[tools])
    build = SimpleNamespace(specialists={"reader": agent}, in_flight=SimpleNamespace(value=0),
                            shared_toolsets={})
    monkeypatch.setattr(run, "registry", SimpleNamespace(orchestrator=agent, loaded=True,
                                                         build=build))
    await admin()
    alice, bob = await dashboard(ALICE), await dashboard(BOB)
    assert (await client.post(f"{URL}/{alice}/refresh")).status_code == 202
    assert (await client.post(f"{URL}/{bob}/refresh", **as_user(BOB))).status_code == 202
    await drr.drain(10)
    assert sorted(seen) == sorted([(f"jwt-of-{ALICE}", ALICE), (f"jwt-of-{BOB}", BOB)])
    for did in (alice, bob):
        assert (await row_of(did)).last_refresh_status == "ok"
    # Nothing of the run leaked into the test's own context.
    assert current_jwt.get() is None


async def test_the_task_holds_a_copy_of_the_request_context(client, gate):
    did = await dashboard()
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    await settle()
    (_, run_id, claimed_at, jwt, caller) = gate.calls[0]
    assert (jwt, caller) == (f"jwt-of-{ALICE}", ALICE)
    assert claimed_at == ds._utc((await row_of(did)).refresh_started_at)
    assert len(run_id) == 36


# ---------------------------------------------------------------------------
# Delete, cancel_all, the startup sweep, retention
# ---------------------------------------------------------------------------
async def test_delete_during_a_refresh_cancels_it_and_leaves_no_row(
        client, monkeypatch, real_agents_and_mcp):
    started = asyncio.Event()
    stopped: list[bool] = []

    async def respond(messages, info):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append(True)
            raise
        return submit(GOOD)

    install(monkeypatch, respond)
    await admin()
    did = await dashboard()
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    await asyncio.wait_for(started.wait(), 5)
    res = await client.delete(f"{URL}/{did}")
    assert res.status_code == 204
    assert stopped == [True]
    await drr.drain(5)
    assert await row_of(did) is None
    assert await snapshot_ids(did) == []
    assert drr.slots_in_use() == ({}, 0)
    refused(await client.get(f"{URL}/{did}/status"), 404, NOT_FOUND)


async def test_cancel_all_records_canceled(client, monkeypatch, real_agents_and_mcp):
    started = asyncio.Event()

    async def respond(messages, info):
        started.set()
        await asyncio.sleep(30)
        return submit(GOOD)

    install(monkeypatch, respond)
    await admin()
    did = await dashboard()
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    await asyncio.wait_for(started.wait(), 5)
    assert await drr.cancel_all() == 0
    row = await row_of(did)
    assert (row.refresh_status, row.last_refresh_status, row.last_refresh_error) == (
        "idle", "failed", "canceled")
    assert drr.slots_in_use() == ({}, 0)


async def test_cancel_all_before_the_first_step_still_records_canceled(gate):
    did = await dashboard()
    await drr.start(did, ALICE)  # the task has not run a step yet
    assert await drr.cancel_all() == 0
    assert gate.calls == []
    row = await row_of(did)
    assert (row.refresh_status, row.last_refresh_status, row.last_refresh_error) == (
        "idle", "failed", "canceled")
    assert drr.slots_in_use() == ({}, 0)


async def test_the_lifespan_sweeps_and_cancels_in_order(monkeypatch):
    import app as app_module

    did = await dashboard()
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == did).values(
            refresh_status="running", refresh_started_at=datetime.now(timezone.utc)))
        await s.commit()
    calls: list[str] = []

    async def noop(*_a, **_k):
        return None

    async def dash_cancel() -> int:
        calls.append("dashboards")
        return 0

    async def chat_cancel() -> None:
        calls.append("chat")

    async def routines_start() -> bool:
        return True

    monkeypatch.setattr(app_module.dashboard_refresh, "cancel_all", dash_cancel)
    monkeypatch.setattr(app_module.webchat_run, "cancel_all_chat_runs", chat_cancel)
    monkeypatch.setattr(app_module.routine_runner, "start", routines_start)
    monkeypatch.setattr(app_module.routine_runner, "stop", noop)
    monkeypatch.setattr(app_module.registry, "reload", noop)
    monkeypatch.setattr(app_module.dynamic_chat_app, "refresh", lambda: None)
    monkeypatch.setattr(app_module, "seed_from_file_if_empty", noop)
    monkeypatch.setattr(app_module, "ensure_ide_seed", noop)
    monkeypatch.setattr(app_module, "DB_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(app_module, "TOKEN_KEEPWARM_SECONDS", 0)
    async with app_module.lifespan(app_module.app):
        row = await row_of(did)
        assert (row.refresh_status, row.last_refresh_status, row.last_refresh_error) == (
            "idle", "failed", "interrupted")
    assert calls == ["dashboards", "chat"]


async def test_the_retention_pass_deletes_old_snapshots_only(monkeypatch):
    import app as app_module

    keep, old = await dashboard(), await dashboard()
    long_ago = datetime.now(timezone.utc) - timedelta(days=400)
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboardSnapshot)
                        .where(ChatDashboardSnapshot.dashboard_id == old)
                        .values(created_at=long_ago))
        await s.execute(update(ChatDashboard).where(ChatDashboard.id == old)
                        .values(updated_at=long_ago, created_at=long_ago))
        await s.commit()
    monkeypatch.setattr(app_module.webchat_store, "CHAT_RETENTION_DAYS", 180)
    await app_module._purge_ide_sessions()
    assert await snapshot_ids(old) == []
    assert await row_of(old) is not None  # the definition is kept
    assert len(await snapshot_ids(keep)) == 1
    monkeypatch.setattr(app_module.webchat_store, "CHAT_RETENTION_DAYS", 0)
    async with SessionLocal() as s:
        await s.execute(update(ChatDashboardSnapshot).values(created_at=long_ago))
        await s.commit()
    await app_module._purge_ide_sessions()  # 0 keeps everything
    assert len(await snapshot_ids(keep)) == 1


# ---------------------------------------------------------------------------
# Final fix round: the delete race, a stubborn task, a claim cut short, a tier
# that changed
# ---------------------------------------------------------------------------
async def test_a_refresh_started_between_cancel_and_delete_is_cancelled(
        client, gate, monkeypatch):
    did = await dashboard()
    real_delete = ds.delete

    async def delete_after_a_refresh_started(db, principal, dashboard_id):
        # A POST .../refresh that lands after the route's first cancel.
        await drr.start(dashboard_id, principal)
        await settle()
        return await real_delete(db, principal, dashboard_id)

    monkeypatch.setattr(ds, "delete", delete_after_a_refresh_started)
    assert (await client.delete(f"{URL}/{did}")).status_code == 204
    assert gate.cancelled == [did]
    await drr.drain(5)
    assert await row_of(did) is None and await snapshot_ids(did) == []
    assert drr.slots_in_use() == ({}, 0)


async def test_a_task_that_ignores_the_cancel_does_not_hold_up_the_delete(
        client, monkeypatch):
    late: list[bool] = []
    entered = asyncio.Event()

    async def stubborn(did, run_id, claimed_at):
        entered.set()
        while True:  # ignores every cancel for a while
            try:
                await asyncio.sleep(0.3)
                break
            except asyncio.CancelledError:
                continue
        async with SessionLocal() as db:
            late.append(await ds.finish_ok(db, did, run_id, json.dumps(GOOD), "m",
                                           claimed_at=claimed_at))
        return "ok"

    monkeypatch.setattr(drr, "run_refresh", stubborn)
    real_cancel = drr.cancel
    monkeypatch.setattr(drr, "cancel", lambda did: real_cancel(did, timeout=0.05))
    did = await dashboard()
    assert (await client.post(f"{URL}/{did}/refresh")).status_code == 202
    await asyncio.wait_for(entered.wait(), 5)
    assert (await client.delete(f"{URL}/{did}")).status_code == 204
    assert late == []  # the delete did not wait for it
    assert await drr.drain(5) == 0
    assert late == [False]  # its late finish wrote nothing
    assert await row_of(did) is None and await snapshot_ids(did) == []


async def test_a_start_cancelled_after_its_claim_frees_the_lock(monkeypatch):
    did = await dashboard()
    real_claim = ds.claim_refresh
    claimed = asyncio.Event()

    async def slow_claim(db, principal, dashboard_id, **kw):
        stamp = await real_claim(db, principal, dashboard_id, **kw)
        claimed.set()
        await asyncio.sleep(0.2)  # committed; the answer is not back yet
        return stamp

    monkeypatch.setattr(ds, "claim_refresh", slow_claim)
    starting = asyncio.ensure_future(drr.start(did, ALICE))
    await asyncio.wait_for(claimed.wait(), 5)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    row = await row_of(did)
    assert (row.refresh_status, row.last_refresh_status, row.last_refresh_error) == (
        "idle", "failed", "canceled")
    assert drr.slots_in_use() == ({}, 0)


async def test_the_same_owner_without_the_developer_role_anymore_is_403(client, gate, roles):
    did = await dashboard(access="advanced")
    assert (await client.post(f"{URL}/{did}/refresh", **DEV)).status_code == 202
    gate.release.set()
    await drr.drain(5)
    # The developer role is withdrawn: the same user, the same dashboard.
    refused(await client.post(f"{URL}/{did}/refresh"), 403, ADVANCED_ONLY)
    assert len(gate.calls) == 1 and drr.slots_in_use() == ({}, 0)
