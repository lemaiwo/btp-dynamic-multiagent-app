"""The routes of web chat routines: ``/chat/api/my/routines``
(``agents/webchat/routine_routes.py``), ``routines`` / ``max_routines`` of
``/chat/api/me`` and the cascade of a personal agent's delete.

Same harness as ``tests/test_webchat_my.py``: the routers on a bare app
behind an ASGI wrapper that binds the principal from a test header.

Run:  .venv/bin/python -m pytest tests/test_webchat_routine_routes.py -q
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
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

from agents import auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConversation,
    ChatRoutine,
    ChatUserAgent,
    ChatUserSkill,
    SessionLocal,
    init_db,
)
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import my_routes, routes, run  # noqa: E402
from agents.webchat import routine_routes as rr  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"
API = "/chat/api"
URL = f"{API}/my/routines"
SECRET = "S3cr3t-value-xyz"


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
        j = current_jwt.set(f"jwt-of-{user}")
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


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatRoutine, ChatUserAgent, ChatUserSkill, ChatConversation, AgentConfig):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_ROUTINES", raising=False)
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a,model-b")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run.catalog, "default_name", lambda: "default-model")
    await init_db()
    await wipe()
    yield
    await wipe()
    auth._validator, auth._validator_checked = saved


async def admin_agent(name: str, *, tier: str = "basic", chat: bool = True) -> None:
    async with SessionLocal() as s:
        s.add(AgentConfig(name=name, description="Admin agent.", instructions="secret",
                          mcp_url="https://mcp.example/mcp", enabled=1,
                          expose_chat=1 if chat else 0, tier=tier))
        await s.commit()


def routine(**over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": "Morning report", "agent_ref": None, "prompt": "Summarise the news.",
        "schedule": {"kind": "daily", "time": "07:30"}, "enabled": True,
    }
    out.update(over)
    return out


ANSWER_KEYS = {"id", "name", "agent_ref", "agent_name", "prompt", "schedule", "enabled",
               "next_run_at", "last_run_at", "last_status", "last_error",
               "last_conversation_id", "failures"}


async def test_create_list_update_delete(client: AsyncClient) -> None:
    assert (await client.get(URL)).json() == []
    r = await client.post(URL, json=routine())
    assert r.status_code == 201, r.text
    created = r.json()
    assert set(created) == ANSWER_KEYS
    assert created["schedule"] == {"kind": "daily", "time": "07:30", "weekday": None}
    assert created["agent_name"] == "Orchestrator" and created["enabled"] is True
    next_run = datetime.fromisoformat(created["next_run_at"])
    assert next_run.tzinfo is not None and next_run > datetime.now(timezone.utc)
    assert (next_run.hour, next_run.minute) == (7, 30)
    assert created["failures"] == 0 and created["last_status"] is None

    listed = (await client.get(URL)).json()
    assert [x["id"] for x in listed] == [created["id"]]

    r = await client.put(f"{URL}/{created['id']}", json=routine(
        name="Weekly", schedule={"kind": "weekly", "time": "18:05", "weekday": 4}))
    assert r.status_code == 200, r.text
    changed = r.json()
    assert changed["name"] == "Weekly"
    assert changed["schedule"] == {"kind": "weekly", "time": "18:05", "weekday": 4}
    assert datetime.fromisoformat(changed["next_run_at"]).weekday() == 4

    r = await client.put(f"{URL}/{created['id']}", json=routine(enabled=False))
    assert r.json()["enabled"] is False and r.json()["next_run_at"] is None

    assert (await client.delete(f"{URL}/{created['id']}")).status_code == 204
    assert (await client.get(URL)).json() == []
    assert (await client.delete(f"{URL}/{created['id']}")).status_code == 404


async def test_another_users_routine_is_404(client: AsyncClient) -> None:
    rid = (await client.post(URL, json=routine())).json()["id"]
    bob = {"x-test-user": BOB}
    assert (await client.get(URL, headers=bob)).json() == []
    r = await client.put(f"{URL}/{rid}", json=routine(name="Mine now"), headers=bob)
    assert r.status_code == 404 and r.json() == {"detail": rr.NOT_FOUND}
    assert (await client.delete(f"{URL}/{rid}", headers=bob)).status_code == 404
    assert (await client.get(URL)).json()[0]["name"] == "Morning report"


async def test_limit_and_name_clash(client: AsyncClient) -> None:
    for i in range(5):
        assert (await client.post(URL, json=routine(name=f"R{i}"))).status_code == 201
    r = await client.post(URL, json=routine(name="Sixth"))
    assert r.status_code == 422 and r.json() == {"detail": "You can have at most 5 routines"}
    await client.delete(f"{URL}/{(await client.get(URL)).json()[0]['id']}")
    r = await client.post(URL, json=routine(name="r1"))
    assert r.status_code == 409 and r.json() == {"detail": rr.NAME_EXISTS}
    other = (await client.get(URL)).json()[-1]["id"]
    r = await client.put(f"{URL}/{other}", json=routine(name="R1"))
    assert r.status_code == 409


async def test_agent_ref_is_checked_as_basic(client: AsyncClient) -> None:
    await admin_agent("helper")
    await admin_agent("abap-dev", tier="advanced")
    await admin_agent("hidden", chat=False)
    r = await client.post(URL, json=routine(agent_ref="admin:helper"))
    assert r.status_code == 201 and r.json()["agent_name"] == "helper"
    r = await client.post(URL, json=routine(name="adv", agent_ref="admin:abap-dev"))
    assert r.status_code == 422 and r.json() == {"detail": rr.NEEDS_BASIC}
    assert rr.NEEDS_BASIC == ("Routines run with basic access: pick an agent that does not "
                              "need advanced access")
    for ref in ("admin:hidden", "admin:nobody", "mine:nope", "bogus", f"admin:{SECRET}"):
        r = await client.post(URL, json=routine(name="x", agent_ref=ref))
        assert r.status_code == 422 and r.json() == {"detail": rr.UNKNOWN_AGENT}, ref
        assert SECRET not in r.text

    mine = (await client.post(f"{API}/my/agents", json={
        "name": "Own", "instructions": "Be brief."})).json()
    deep = (await client.post(f"{API}/my/agents", json={
        "name": "Deep", "instructions": "Be thorough.", "deep": True})).json()
    assert (await client.post(URL, json=routine(name="own", agent_ref=mine["ref"]))
            ).json()["agent_name"] == "Own"
    r = await client.post(URL, json=routine(name="deep", agent_ref=deep["ref"]))
    assert r.status_code == 422 and r.json() == {"detail": rr.NEEDS_BASIC}
    # Bob cannot name Alice's personal agent.
    r = await client.post(URL, json=routine(name="b", agent_ref=mine["ref"]),
                          headers={"x-test-user": BOB})
    assert r.json() == {"detail": rr.UNKNOWN_AGENT}


async def test_a_disabled_routine_can_be_saved_while_its_agent_is_gone(
        client: AsyncClient) -> None:
    await admin_agent("helper")
    rid = (await client.post(URL, json=routine(agent_ref="admin:helper"))).json()["id"]
    async with SessionLocal() as s:
        await s.execute(update(AgentConfig).where(AgentConfig.name == "helper")
                        .values(tier="advanced"))
        await s.commit()
    r = await client.put(f"{URL}/{rid}", json=routine(agent_ref="admin:helper", enabled=False))
    assert r.status_code == 200 and r.json()["enabled"] is False
    r = await client.put(f"{URL}/{rid}", json=routine(agent_ref="admin:helper"))
    assert r.status_code == 422 and r.json() == {"detail": rr.NEEDS_BASIC}


async def test_enabling_again_resets_failures(client: AsyncClient) -> None:
    rid = (await client.post(URL, json=routine())).json()["id"]
    async with SessionLocal() as s:
        await s.execute(update(ChatRoutine).where(ChatRoutine.id == rid).values(
            enabled=0, next_run_at=None, failures=5, last_status="disabled",
            last_error="run_failed"))
        await s.commit()
    listed = (await client.get(URL)).json()[0]
    assert (listed["enabled"], listed["failures"], listed["last_status"]) == \
        (False, 5, "disabled")
    out = (await client.put(f"{URL}/{rid}", json=routine())).json()
    assert (out["enabled"], out["failures"], out["last_error"], out["last_status"]) == \
        (True, 0, None, None)
    assert out["next_run_at"] is not None


@pytest.mark.parametrize("raw", [
    routine(extra=SECRET),
    routine(enabled="yes"),
    routine(prompt=f"{SECRET}\x07"),
    routine(prompt="x" * 4001),
    routine(schedule={"kind": "weekly", "time": "07:30"}),
    routine(schedule={"kind": "daily", "time": "07:30", "weekday": 2}),
    routine(schedule={"kind": "daily", "time": SECRET}),
    routine(name=SECRET + "/"),
    {"name": "only"},
])
async def test_refused_bodies_echo_nothing(client: AsyncClient, raw: dict[str, Any]) -> None:
    r = await client.post(URL, json=raw)
    assert r.status_code == 422, r.text
    assert SECRET not in r.text
    for item in r.json()["detail"]:
        assert set(item) == {"loc", "msg", "type"}
    async with SessionLocal() as s:
        assert (await s.execute(select(ChatRoutine))).first() is None


async def test_switch_off_answers_404_everywhere(client: AsyncClient, monkeypatch) -> None:
    rid = (await client.post(URL, json=routine())).json()["id"]
    monkeypatch.setenv("CHAT_ROUTINES", "0")
    assert (await client.get(URL)).status_code == 404
    assert (await client.post(URL, json=routine(name="x"))).status_code == 404
    assert (await client.post(URL, json={"bad": 1})).status_code == 404
    assert (await client.put(f"{URL}/{rid}", json=routine())).status_code == 404
    assert (await client.delete(f"{URL}/{rid}")).status_code == 404
    me = (await client.get(f"{API}/me")).json()
    assert me["routines"] is False and me["max_routines"] == 5
    monkeypatch.setenv("CHAT_ROUTINES", "1")
    assert len((await client.get(URL)).json()) == 1


async def test_me_announces_routines(client: AsyncClient) -> None:
    me = (await client.get(f"{API}/me")).json()
    assert me["routines"] is True and me["max_routines"] == 5


async def test_deleting_a_personal_agent_switches_its_routines_off(client: AsyncClient) -> None:
    mine = (await client.post(f"{API}/my/agents", json={
        "name": "Own", "instructions": "Be brief."})).json()
    rid = (await client.post(URL, json=routine(agent_ref=mine["ref"]))).json()["id"]
    other = (await client.post(URL, json=routine(name="Other"))).json()["id"]
    assert (await client.delete(f"{API}/my/agents/{mine['id']}")).status_code == 204
    by_id = {x["id"]: x for x in (await client.get(URL)).json()}
    assert by_id[rid]["enabled"] is False and by_id[rid]["next_run_at"] is None
    assert by_id[rid]["last_error"] == "agent_unavailable"
    assert by_id[rid]["last_status"] == "disabled"
    assert by_id[rid]["agent_name"] == "Agent (deleted)"
    assert by_id[other]["enabled"] is True


async def test_a_personal_agent_saved_as_advanced_switches_its_routines_off(
        client: AsyncClient) -> None:
    mine = (await client.post(f"{API}/my/agents", json={
        "name": "Own", "instructions": "Be brief."})).json()
    rid = (await client.post(URL, json=routine(agent_ref=mine["ref"]))).json()["id"]
    other = (await client.post(URL, json=routine(name="Other"))).json()["id"]
    # A save that keeps it basic changes nothing.
    r = await client.put(f"{API}/my/agents/{mine['id']}", json={
        "name": "Own", "instructions": "Be briefer."})
    assert r.status_code == 200
    assert all(x["enabled"] for x in (await client.get(URL)).json())
    r = await client.put(f"{API}/my/agents/{mine['id']}", json={
        "name": "Own", "instructions": "Be thorough.", "deep": True})
    assert r.status_code == 200 and r.json()["tier"] == "advanced"
    by_id = {x["id"]: x for x in (await client.get(URL)).json()}
    assert by_id[rid]["enabled"] is False and by_id[rid]["next_run_at"] is None
    assert by_id[rid]["last_error"] == "agent_unavailable"
    assert by_id[other]["enabled"] is True


async def test_a_personal_agent_that_consults_an_advanced_agent_switches_routines_off(
        client: AsyncClient) -> None:
    await admin_agent("abap-dev", tier="advanced")
    mine = (await client.post(f"{API}/my/agents", json={
        "name": "Own", "instructions": "Be brief."})).json()
    rid = (await client.post(URL, json=routine(agent_ref=mine["ref"]))).json()["id"]
    r = await client.put(f"{API}/my/agents/{mine['id']}", json={
        "name": "Own", "instructions": "Be brief.", "consults": ["abap-dev"]})
    assert r.status_code == 200 and r.json()["tier"] == "advanced"
    assert (await client.get(URL)).json()[0]["enabled"] is False
    assert rid


async def test_a_crlf_prompt_is_stored_with_line_feeds(client: AsyncClient) -> None:
    r = await client.post(URL, json=routine(prompt="Line one\r\nLine two\r"))
    assert r.status_code == 201, r.text
    assert r.json()["prompt"] == "Line one\nLine two\n"
