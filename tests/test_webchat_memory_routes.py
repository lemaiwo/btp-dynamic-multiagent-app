"""The routes of agent memory: ``/chat/api/my/memory``
(``agents/webchat/memory_routes.py``), ``memory`` of ``/chat/api/me`` and the
notes of a personal agent that is deleted.

Same harness as ``tests/test_webchat_routine_routes.py``: the routers on a
bare app behind an ASGI wrapper that binds the principal from a test header.

Run:  .venv/bin/python -m pytest tests/test_webchat_memory_routes.py -q
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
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

from agents import access, auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatMemoryNote,
    ChatUserAgent,
    ChatUserSettings,
    SessionLocal,
    init_db,
)
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import memory_store as ms  # noqa: E402
from agents.webchat import my_routes, routes, run  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"
API = "/chat/api"
URL = f"{API}/my/memory"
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
        for model in (ChatMemoryNote, ChatUserSettings, ChatUserAgent, AgentConfig):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_MEMORY", raising=False)
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run.catalog, "default_name", lambda: "default-model")
    await init_db()
    await wipe()
    yield
    await wipe()
    auth._validator, auth._validator_checked = saved


async def admin_agent(name: str, chat_memory: int = 1, tier: str = "basic") -> None:
    async with SessionLocal() as s:
        s.add(AgentConfig(name=name, description="d", instructions="i",
                          mcp_url="https://mcp.example/mcp", enabled=1, expose_chat=1,
                          chat_memory=chat_memory, tier=tier))
        await s.commit()


async def my_agent(client, name: str = "Helper") -> str:
    r = await client.post(f"{API}/my/agents", json={
        "name": name, "description": "", "instructions": "Help.", "skills": [],
        "consults": []})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def post(client, scope: str = "shared", title: str = "Role",
               content: str = "Architect", user: str = ALICE):
    return await client.post(f"{URL}/notes", json={"scope": scope, "title": title,
                                                   "content": content},
                             headers={"x-test-user": user})


async def test_me_says_memory(client, monkeypatch):
    assert (await client.get(f"{API}/me")).json()["memory"] is True
    monkeypatch.setenv("CHAT_MEMORY", "0")
    assert (await client.get(f"{API}/me")).json()["memory"] is False
    assert (await client.get(URL)).status_code == 404


async def test_an_empty_memory(client):
    out = (await client.get(URL)).json()
    assert out == {"enabled": True, "limits": {"notes": 50, "content": 4000, "title": 80},
                   "scopes": [{"scope": "shared", "kind": "shared", "name": "About me",
                               "exists": True, "active": True, "notes": []}]}


async def test_crud_and_the_listing(client):
    await admin_agent("btp-admin")
    mine = await my_agent(client)
    r = await post(client)
    assert r.status_code == 201, r.text
    note = r.json()
    assert set(note) == {"id", "scope", "title", "content", "updated_at", "updated_by"}
    assert (note["scope"], note["updated_by"]) == ("shared", "user")
    for scope in ("orchestrator", "admin:btp-admin", f"mine:{mine}"):
        assert (await post(client, scope=scope, title=scope[:5])).status_code == 201
    # a scope whose agent went away is still listed
    async with SessionLocal() as s:
        await ms.create_note(s, ALICE, "admin:gone", "Old", "x", updated_by=ms.BY_AGENT)
    listed = (await client.get(URL)).json()["scopes"]
    assert [(x["scope"], x["kind"], x["name"], x["exists"], x["active"])
            for x in listed] == [
        ("shared", "shared", "About me", True, True),
        ("orchestrator", "orchestrator", "Orchestrator", True, True),
        ("admin:btp-admin", "admin", "btp-admin", True, True),
        ("admin:gone", "admin", "gone", False, False),
        (f"mine:{mine}", "mine", "Helper", True, True),
    ]
    assert set(listed[0]["notes"][0]) == {"id", "title", "summary", "updated_at", "updated_by"}
    got = await client.get(f"{URL}/notes/{note['id']}")
    assert got.status_code == 200 and got.json()["content"] == "Architect"
    r = await client.put(f"{URL}/notes/{note['id']}", json={"title": "Role", "content": "CTO"})
    assert r.status_code == 200 and r.json()["content"] == "CTO"
    assert (await client.delete(f"{URL}/notes/{note['id']}")).status_code == 204
    assert (await client.get(f"{URL}/notes/{note['id']}")).status_code == 404
    assert (await client.delete(URL, params={"scope": "admin:gone"})).status_code == 204
    assert "admin:gone" not in [x["scope"] for x in (await client.get(URL)).json()["scopes"]]
    assert (await client.delete(URL)).status_code == 204
    assert [x["scope"] for x in (await client.get(URL)).json()["scopes"]] == ["shared"]


async def test_another_users_note_is_404(client):
    nid = (await post(client)).json()["id"]
    bob = {"x-test-user": BOB}
    for method, kw in (("GET", {}), ("PUT", {"json": {"title": "x", "content": "y"}}),
                       ("DELETE", {})):
        r = await client.request(method, f"{URL}/notes/{nid}", headers=bob, **kw)
        assert r.status_code == 404 and r.json() == {"detail": "No such note"}
    assert (await client.delete(URL, headers=bob)).status_code == 204
    assert (await client.get(f"{URL}/notes/{nid}")).status_code == 200


@pytest.mark.parametrize("body,detail", [
    ({"scope": "shared", "title": "", "content": "c"}, "title: "),
    ({"scope": "shared", "title": "t" * 81, "content": "c"}, "title: "),
    ({"scope": "shared", "title": "t", "content": " "}, "content: "),
    ({"scope": "shared", "title": "t", "content": "a\x00" + SECRET}, "content: "),
    ({"scope": "admin:nobody", "title": "t", "content": "c"}, "scope: "),
    ({"scope": "mine:" + SECRET, "title": "t", "content": "c"}, "scope: "),
    ({"scope": SECRET, "title": "t", "content": "c"}, "scope: "),
])
async def test_refusals_name_the_field_and_echo_nothing(client, body, detail):
    r = await client.post(f"{URL}/notes", json=body)
    assert r.status_code == 422
    assert r.json()["detail"].startswith(detail) and SECRET not in r.text


@pytest.mark.parametrize("body", [
    {"scope": "shared", "title": "t"},
    {"scope": "shared", "title": "t", "content": "c", "extra": 1},
    {"scope": "shared", "title": 5, "content": "c"},
])
async def test_a_malformed_body_is_the_apps_422(client, body):
    r = await client.post(f"{URL}/notes", json=body)
    assert r.status_code == 422 and isinstance(r.json()["detail"], list)


async def test_a_personal_agent_of_another_user_is_no_scope(client):
    mine = await my_agent(client)
    r = await post(client, scope=f"mine:{mine}", user=BOB)
    assert r.status_code == 422 and r.json()["detail"].startswith("scope: ")


async def test_a_full_memory_is_409(client):
    async with SessionLocal() as s:
        for i in range(ms.MAX_NOTES):
            await ms.create_note(s, ALICE, "shared", f"n{i}", "c", updated_by=ms.BY_USER)
    r = await post(client)
    assert r.status_code == 409 and r.json() == {"detail": "This memory is full (50 notes)"}


async def test_a_malformed_scope_to_delete_is_422(client):
    r = await client.delete(URL, params={"scope": SECRET})
    assert r.status_code == 422 and r.json() == {"detail": "scope: not a memory scope"}


async def test_the_switch(client):
    r = await client.put(f"{URL}/settings", json={"enabled": False})
    assert r.status_code == 200 and r.json() == {"enabled": False}
    assert (await client.get(URL)).json()["enabled"] is False
    assert (await client.get(URL, headers={"x-test-user": BOB})).json()["enabled"] is True
    assert (await client.put(f"{URL}/settings", json={"enabled": "no"})).status_code == 422
    assert (await client.put(f"{URL}/settings", json={"enabled": True})).json() == {
        "enabled": True}


async def test_deleting_a_personal_agent_deletes_its_notes(client):
    mine = await my_agent(client)
    await post(client, scope=f"mine:{mine}")
    await post(client, scope="shared")
    assert (await client.delete(f"{API}/my/agents/{mine}")).status_code == 204
    async with SessionLocal() as s:
        assert [n.scope for n in await ms.list_notes(s, ALICE)] == ["shared"]


async def test_an_admin_agent_with_a_spaced_name_is_a_memory_scope(client):
    """Admin agent names may hold spaces (the admin name rule; the seed has
    one): add a note, list it, delete the scope."""
    await admin_agent("ABAP Development Agent")
    scope = "admin:ABAP Development Agent"
    r = await post(client, scope=scope)
    assert r.status_code == 201, r.text
    listed = (await client.get(URL)).json()["scopes"]
    assert [(x["scope"], x["name"], x["exists"], x["active"]) for x in listed][1] == (
        scope, "ABAP Development Agent", True, True)
    assert (await client.delete(URL, params={"scope": scope})).status_code == 204
    assert [x["scope"] for x in (await client.get(URL)).json()["scopes"]] == ["shared"]


@pytest.mark.parametrize("scope", ["admin:   ", "admin:a/b", "admin:" + "a" * 65,
                                   "mine:not-an-id!", "mine:ABC"])
async def test_a_scope_of_another_form_is_refused(client, scope):
    r = await post(client, scope=scope)
    assert r.status_code == 422
    assert r.json() == {"detail": "scope: not a memory you can write to"}
    r = await client.delete(URL, params={"scope": scope})
    assert r.status_code == 422 and r.json() == {"detail": "scope: not a memory scope"}


async def test_an_agent_with_memory_off_is_kept_but_not_active(client):
    """Notes stay listed (exists), no turn reads them (active false): no new
    note, but the existing ones can be edited and deleted."""
    await admin_agent("quiet", chat_memory=0)
    async with SessionLocal() as s:
        nid = (await ms.create_note(s, ALICE, "admin:quiet", "Old", "x",
                                    updated_by=ms.BY_AGENT)).id
    [_, quiet] = (await client.get(URL)).json()["scopes"]
    assert (quiet["exists"], quiet["active"]) == (True, False)
    r = await post(client, scope="admin:quiet")
    assert r.status_code == 422 and r.json() == {"detail": "scope: not a memory you can write to"}
    r = await client.put(f"{URL}/notes/{nid}", json={"title": "Old", "content": "y"})
    assert r.status_code == 200
    assert (await client.delete(f"{URL}/notes/{nid}")).status_code == 204


async def test_an_agent_above_the_callers_tier_is_not_active(client, monkeypatch):
    await admin_agent("dev-agent", tier="advanced")
    async with SessionLocal() as s:
        await ms.create_note(s, ALICE, "admin:dev-agent", "Old", "x", updated_by=ms.BY_AGENT)
    assert (await post(client, scope="admin:dev-agent")).status_code == 201
    monkeypatch.setattr(access, "caller_is_developer", lambda: False)
    [_, dev] = (await client.get(URL)).json()["scopes"]
    assert (dev["exists"], dev["active"]) == (True, False)
    r = await post(client, scope="admin:dev-agent")
    assert r.status_code == 422 and r.json() == {"detail": "scope: not a memory you can write to"}
    assert (await post(client, scope="orchestrator")).status_code == 201
