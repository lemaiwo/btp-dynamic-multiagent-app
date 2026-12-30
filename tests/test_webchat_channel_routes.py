"""The membership routes of team channels (``agents/webchat/channel_routes.py``)
and the channel parts of ``GET /chat/api/me``.

Same harness as ``tests/test_webchat_routine_routes.py``: the routers on a
bare app behind an ASGI wrapper that binds the principal (and, with the fake
validator on, the claims) from a test header. Everything a non-member asks
about a channel is a 404, never a 403; so is an owner action of a member.

Run:  .venv/bin/python -m pytest tests/test_webchat_channel_routes.py -q
"""

from __future__ import annotations

import os
import sys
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
from agents.auth import current_claims, current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatChannelAgent,
    ChatChannelInvite,
    ChatChannelMember,
    ChatChannelMention,
    ChatConversation,
    ChatKnownUser,
    ChatMessage,
    SessionLocal,
    init_db,
)
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import channel_routes, my_routes, routes, run  # noqa: E402
from agents.webchat import channels_store as cs  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
API = "/chat/api"
CH = f"{API}/channels"

DEV = ["user", "developer"]
BASIC_SCOPES = ["user"]
CLAIMS: dict[str, dict[str, Any]] = {
    ALICE: {"user_name": ALICE, "given_name": "Alice", "family_name": "Able",
            "email": ALICE, "scope": DEV},
    BOB: {"user_name": BOB, "given_name": "Bob", "family_name": "Basic",
          "email": BOB, "scope": BASIC_SCOPES},
    CAROL: {"user_name": CAROL, "name": "Carol Dev", "email": CAROL, "scope": DEV},
    "robot": {"client_id": "sb-robot", "grant_type": "client_credentials", "scope": DEV},
}


class FakeValidator:
    def has_scope(self, payload: dict[str, Any], scope: str) -> bool:
        return scope in (payload.get("scope") or [])


def bound_app() -> Any:
    inner = FastAPI()
    inner.include_router(routes.router)
    inner.include_router(my_routes.router)
    inner.include_router(channel_routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        user = dict(scope["headers"]).get(b"x-test-user", ALICE.encode()).decode()
        p = current_principal.set(user)
        j = current_jwt.set(f"jwt-of-{user}")
        c = current_claims.set(CLAIMS.get(user))
        try:
            await inner(scope, receive, send)
        finally:
            current_principal.reset(p)
            current_jwt.reset(j)
            current_claims.reset(c)

    return asgi


def as_(user: str) -> dict[str, str]:
    return {"x-test-user": user}


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=bound_app()),
                           base_url="http://test") as c:
        yield c


@pytest.fixture
def validator():
    auth._validator, auth._validator_checked = FakeValidator(), True


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatChannelMention, ChatChannelInvite, ChatChannelAgent,
                      ChatChannelMember, ChatKnownUser, ChatMessage, ChatConversation,
                      AgentConfig):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    monkeypatch.setattr(run.catalog, "default_name", lambda: "default-model")
    await init_db()
    await wipe()
    yield
    await wipe()
    auth._validator, auth._validator_checked = saved


async def admin_agent(name: str, *, tier: str = "basic", chat: bool = True,
                      enabled: bool = True, safe: bool = False) -> None:
    async with SessionLocal() as s:
        s.add(AgentConfig(name=name, description="Helps.", instructions="secret",
                          mcp_url="https://mcp.example/mcp", enabled=1 if enabled else 0,
                          expose_chat=1 if chat else 0, tier=tier,
                          channel_safe=1 if safe else 0))
        await s.commit()


async def known(*users: str, advanced: bool = False) -> None:
    async with SessionLocal() as s:
        for u in users:
            await cs.upsert_known_user(s, u, name=u.split("@")[0].title(), email=u,
                                       advanced=advanced)


async def make(client: AsyncClient, name: str = "Team", user: str = ALICE) -> dict[str, Any]:
    r = await client.post(CH, json={"name": name}, headers=as_(user))
    assert r.status_code == 201, r.text
    return r.json()


DETAIL_KEYS = {"id", "name", "owner", "role", "access", "members", "agents", "invite",
               "notice"}


# --- /me and the known users ----------------------------------------------------

async def test_me_says_channels_and_records_the_signed_in_caller(client, validator) -> None:
    r = await client.get(f"{API}/me", headers=as_(ALICE))
    assert r.status_code == 200 and r.json()["channels"] is True
    await client.get(f"{API}/me", headers=as_(BOB))
    async with SessionLocal() as s:
        alice = await s.get(ChatKnownUser, ALICE)
        bob = await s.get(ChatKnownUser, BOB)
    assert (alice.name, alice.email, alice.advanced) == ("Alice Able", ALICE, 1)
    assert (bob.name, bob.advanced) == ("Bob Basic", 0)


async def test_me_records_nobody_for_a_client_token(client, validator) -> None:
    r = await client.get(f"{API}/me", headers=as_("robot"))
    assert r.status_code == 200 and r.json()["channels"] is True
    async with SessionLocal() as s:
        assert (await s.execute(select(ChatKnownUser))).scalars().all() == []


async def test_a_client_token_is_refused_by_every_channel_route(client, validator) -> None:
    for method, url in (("GET", CH), ("POST", CH), ("GET", f"{API}/users?q=bob")):
        r = await client.request(method, url, json={"name": "x"}, headers=as_("robot"))
        assert r.status_code == 403, (method, url)
        assert r.json() == {"detail": "A signed-in user is required"}


async def test_the_user_search_wants_3_to_100_characters_and_excludes_the_caller(
        client) -> None:
    await known(ALICE, BOB, CAROL)
    for q in ("ab", "  ab  ", "x" * 101):
        r = await client.get(f"{API}/users", params={"q": q})
        assert r.status_code == 422 and r.json() == {
            "detail": "q must be 3 to 100 characters"}, q
    assert (await client.get(f"{API}/users")).status_code == 422
    r = await client.get(f"{API}/users", params={"q": "example.com"})
    assert r.status_code == 200
    assert sorted(u["principal"] for u in r.json()) == [BOB, CAROL]
    assert r.json()[0].keys() == {"principal", "name", "email"}


# --- create, list, detail, rename, delete ----------------------------------------

async def test_the_owner_creates_lists_renames_and_deletes(client) -> None:
    created = await make(client)
    assert set(created) == DETAIL_KEYS
    assert (created["name"], created["owner"], created["role"]) == ("Team", ALICE, "owner")
    # The creator is recorded as a known user from the token's claims.
    assert created["members"] == [{"principal": ALICE, "name": "Alice Able", "role": "owner"}]
    assert created["agents"] == [] and created["invite"] == {"active": False}
    assert "visible to every member" in created["notice"]
    listed = (await client.get(CH)).json()
    assert [(c["id"], c["role"], c["members"], c["agents"], c["unread"], c["status"])
            for c in listed] == [(created["id"], "owner", 1, 0, 0, "idle")]
    r = await client.patch(f"{CH}/{created['id']}", json={"name": "Ops"})
    assert r.status_code == 200 and r.json()["name"] == "Ops"
    r = await client.patch(f"{CH}/{created['id']}", json={"name": " \n "})
    assert r.status_code == 422 and r.json() == {"detail": "name must not be empty"}
    r = await client.patch(f"{CH}/{created['id']}", json={"name": "Ops", "x": 1})
    assert r.status_code == 422 and '"input"' not in r.text
    assert (await client.delete(f"{CH}/{created['id']}")).status_code == 204
    assert (await client.get(f"{CH}/{created['id']}")).status_code == 404
    assert (await client.get(CH)).json() == []


async def test_a_channel_is_never_a_chat_and_a_chat_never_a_channel(client) -> None:
    channel = await make(client)
    chat = (await client.post(f"{API}/conversations", json={"title": "c"})).json()
    cid = channel["id"]
    assert [c["id"] for c in (await client.get(f"{API}/conversations")).json()] == [chat["id"]]
    for method, url in (("GET", f"{API}/conversations/{cid}"),
                        ("PATCH", f"{API}/conversations/{cid}"),
                        ("DELETE", f"{API}/conversations/{cid}"),
                        ("POST", f"{API}/conversations/{cid}/cancel"),
                        ("GET", f"{API}/conversations/{cid}/stream"),
                        ("GET", f"{API}/conversations/{cid}/context")):
        r = await client.request(method, url, json={"title": "x"} if method == "PATCH" else None)
        assert r.status_code == 404, (method, url)
        assert r.json() == {"detail": "No such conversation"}
    r = await client.post(f"{API}/conversations/{cid}/messages", data={"text": "hi"})
    assert r.status_code == 404
    assert (await client.get(f"{CH}/{chat['id']}")).status_code == 404
    assert [c["id"] for c in (await client.get(CH)).json()] == [cid]


async def test_a_non_member_gets_404_everywhere_and_a_member_404_for_owner_actions(
        client) -> None:
    await known(BOB, CAROL)
    await admin_agent("helper")
    cid = (await make(client))["id"]
    assert (await client.post(f"{CH}/{cid}/members", json={"principal": BOB})).status_code == 200
    calls = (("GET", f"{CH}/{cid}", None), ("PATCH", f"{CH}/{cid}", {"name": "x"}),
             ("DELETE", f"{CH}/{cid}", None),
             ("POST", f"{CH}/{cid}/members", {"principal": CAROL}),
             ("DELETE", f"{CH}/{cid}/members/{ALICE}", None),
             ("POST", f"{CH}/{cid}/agents", {"name": "helper"}),
             ("DELETE", f"{CH}/{cid}/agents/helper", None),
             ("POST", f"{CH}/{cid}/invite", None), ("DELETE", f"{CH}/{cid}/invite", None),
             ("POST", f"{CH}/{cid}/leave", None),
             ("GET", f"{CH}/{cid}/messages", None))
    for method, url, body in calls:
        r = await client.request(method, url, json=body, headers=as_(CAROL))
        assert r.status_code == 404, (method, url, r.text)
        assert r.json() == {"detail": "No such channel"}
    for method, url, body in calls[1:9]:
        r = await client.request(method, url, json=body, headers=as_(BOB))
        assert r.status_code == 404, (method, url, r.text)
    detail = (await client.get(f"{CH}/{cid}", headers=as_(BOB))).json()
    assert detail["role"] == "member" and detail["owner"] == ALICE
    assert (await client.get(f"{CH}/{cid}/messages", headers=as_(BOB))).json() == []
    assert (await client.get(f"{CH}/no-such-id")).status_code == 404


async def test_delete_is_refused_while_an_agent_runs(client) -> None:
    cid = (await make(client))["id"]
    async with SessionLocal() as s:
        await s.execute(update(ChatConversation).where(ChatConversation.id == cid)
                        .values(status="running"))
        await s.commit()
    r = await client.delete(f"{CH}/{cid}")
    assert r.status_code == 409 and r.json() == {"detail": "an agent is answering"}


# --- people ----------------------------------------------------------------------

async def test_people_are_known_users_and_the_owner_stays(client) -> None:
    await known(BOB, CAROL)
    cid = (await make(client))["id"]
    r = await client.post(f"{CH}/{cid}/members", json={"principal": "nobody@example.com"})
    assert r.status_code == 422 and r.json() == {"detail": "Unknown user"}
    assert "nobody" not in r.text
    r = await client.post(f"{CH}/{cid}/members", json={"principal": BOB})
    assert r.status_code == 200
    assert {m["principal"]: m["role"] for m in r.json()["members"]} == {
        ALICE: "owner", BOB: "member"}
    assert {m["principal"]: m["name"] for m in r.json()["members"]}[BOB] == "Bob"
    r = await client.post(f"{CH}/{cid}/members", json={"principal": BOB})
    assert r.status_code == 409 and r.json() == {"detail": "This person is already a member"}
    r = await client.delete(f"{CH}/{cid}/members/{ALICE}")
    assert r.status_code == 409 and r.json() == {"detail": "The owner cannot be removed"}
    r = await client.post(f"{CH}/{cid}/leave")
    assert r.status_code == 409 and r.json() == {"detail": "The owner cannot leave the channel"}
    assert (await client.delete(f"{CH}/{cid}/members/{CAROL}")).status_code == 404
    assert (await client.delete(f"{CH}/{cid}/members/{BOB}")).status_code == 204
    assert (await client.get(f"{CH}/{cid}", headers=as_(BOB))).status_code == 404
    await client.post(f"{CH}/{cid}/members", json={"principal": CAROL})
    assert (await client.post(f"{CH}/{cid}/leave", headers=as_(CAROL))).status_code == 204
    assert (await client.get(CH, headers=as_(CAROL))).json() == []


async def test_a_channel_holds_at_most_50_people(client) -> None:
    cid = (await make(client))["id"]
    others = [f"p{n:02}@example.com" for n in range(50)]
    await known(*others)
    async with SessionLocal() as s:
        s.add_all([ChatChannelMember(conversation_id=cid, principal=p, role="member")
                   for p in others[:49]])
        await s.commit()
    r = await client.post(f"{CH}/{cid}/members", json={"principal": others[49]})
    assert r.status_code == 422 and r.json() == {"detail": "A channel has at most 50 people"}


# --- agents -----------------------------------------------------------------------

async def test_agents_must_be_chat_usable_and_at_most_10(client) -> None:
    await admin_agent("helper", safe=True)
    await admin_agent("hidden", chat=False)
    await admin_agent("off", enabled=False)
    cid = (await make(client))["id"]
    for name in ("hidden", "off", "missing"):
        r = await client.post(f"{CH}/{cid}/agents", json={"name": name})
        assert r.status_code == 422 and r.json() == {"detail": "Unknown agent"}, name
    r = await client.post(f"{CH}/{cid}/agents", json={"name": "helper"})
    assert r.status_code == 200
    assert r.json()["agents"] == [{"name": "helper", "description": "Helps.", "tier": "basic",
                                   "channel_safe": True, "answering": True}]
    r = await client.post(f"{CH}/{cid}/agents", json={"name": "helper"})
    assert r.status_code == 409 and r.json() == {"detail": "This agent is already in the channel"}
    # An agent switched off later stays listed but does not answer.
    async with SessionLocal() as s:
        await s.execute(update(AgentConfig).where(AgentConfig.name == "helper")
                        .values(expose_chat=0))
        await s.commit()
    assert (await client.get(f"{CH}/{cid}")).json()["agents"][0]["answering"] is False
    assert (await client.delete(f"{CH}/{cid}/agents/helper")).status_code == 204
    assert (await client.delete(f"{CH}/{cid}/agents/helper")).status_code == 404
    for n in range(11):
        await admin_agent(f"a{n:02}")
    for n in range(10):
        assert (await client.post(f"{CH}/{cid}/agents", json={"name": f"a{n:02}"})
                ).status_code == 200
    r = await client.post(f"{CH}/{cid}/agents", json={"name": "a10"})
    assert r.status_code == 422 and r.json() == {"detail": "A channel has at most 10 agents"}


async def test_the_advanced_rules_for_agents_and_people(client, validator) -> None:
    for user in (ALICE, BOB, CAROL):
        assert (await client.get(f"{API}/me", headers=as_(user))).status_code == 200
    await admin_agent("dev-agent", tier="advanced")
    await admin_agent("helper")
    cid = (await make(client))["id"]
    assert (await client.get(f"{CH}/{cid}")).json()["access"] == "advanced"
    await client.post(f"{CH}/{cid}/members", json={"principal": BOB})
    assert (await client.get(f"{CH}/{cid}")).json()["access"] == "basic"
    r = await client.post(f"{CH}/{cid}/agents", json={"name": "dev-agent"})
    assert r.status_code == 422
    assert r.json() == {"detail": "An advanced agent needs every member to have advanced access"}
    assert (await client.post(f"{CH}/{cid}/agents", json={"name": "helper"})).status_code == 200
    assert (await client.delete(f"{CH}/{cid}/members/{BOB}")).status_code == 204
    r = await client.post(f"{CH}/{cid}/agents", json={"name": "dev-agent"})
    assert r.status_code == 200
    assert {a["name"]: a["answering"] for a in r.json()["agents"]} == {
        "dev-agent": True, "helper": True}
    advanced_only = {"detail": "This channel has advanced agents: "
                               "add only people with advanced access"}
    r = await client.post(f"{CH}/{cid}/members", json={"principal": BOB})
    assert r.status_code == 422 and r.json() == advanced_only
    assert (await client.post(f"{CH}/{cid}/members", json={"principal": CAROL})
            ).status_code == 200
    url = (await client.post(f"{CH}/{cid}/invite")).json()["url"]
    token = url.split("#/join/", 1)[1]
    r = await client.post(f"{CH}/join", json={"token": token}, headers=as_(BOB))
    assert r.status_code == 422 and r.json() == advanced_only


async def test_a_basic_caller_cannot_create_an_advanced_agent_channel(client, validator) -> None:
    await client.get(f"{API}/me", headers=as_(BOB))
    await admin_agent("dev-agent", tier="advanced")
    cid = (await make(client, user=BOB))["id"]
    detail = (await client.get(f"{CH}/{cid}", headers=as_(BOB))).json()
    assert detail["access"] == "basic"
    r = await client.post(f"{CH}/{cid}/agents", json={"name": "dev-agent"}, headers=as_(BOB))
    assert r.status_code == 422


# --- invite and join ------------------------------------------------------------

async def test_the_invite_link_is_shown_once_and_a_reset_replaces_it(
        client, monkeypatch) -> None:
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://approuter.example.com/")
    cid = (await make(client))["id"]
    r = await client.post(f"{CH}/{cid}/invite")
    assert r.status_code == 200 and set(r.json()) == {"url"}
    url = r.json()["url"]
    # The page is at the root (/chat only redirects there).
    assert url.startswith("https://approuter.example.com/#/join/")
    assert len(url.split("#/join/", 1)[1]) >= 43
    token = url.split("#/join/", 1)[1]
    detail = (await client.get(f"{CH}/{cid}")).json()
    assert detail["invite"] == {"active": True} and token not in str(detail)
    r = await client.post(f"{CH}/join", json={"token": token}, headers=as_(BOB))
    assert r.status_code == 200 and r.json()["role"] == "member" and r.json()["id"] == cid
    again = await client.post(f"{CH}/join", json={"token": token}, headers=as_(BOB))
    assert again.status_code == 200 and again.json()["role"] == "member"
    newer = (await client.post(f"{CH}/{cid}/invite")).json()["url"].split("#/join/", 1)[1]
    r = await client.post(f"{CH}/join", json={"token": token}, headers=as_(CAROL))
    assert r.status_code == 404 and r.json() == {"detail": "No such channel"}
    assert token not in r.text
    assert (await client.delete(f"{CH}/{cid}/invite")).status_code == 204
    assert (await client.get(f"{CH}/{cid}")).json()["invite"] == {"active": False}
    r = await client.post(f"{CH}/join", json={"token": newer}, headers=as_(CAROL))
    assert r.status_code == 404
    r = await client.post(f"{CH}/join", json={"token": 5}, headers=as_(CAROL))
    assert r.status_code == 422


async def test_joining_a_full_channel_is_refused(client) -> None:
    cid = (await make(client))["id"]
    async with SessionLocal() as s:
        s.add_all([ChatChannelMember(conversation_id=cid, principal=f"p{n}@x", role="member")
                   for n in range(49)])
        await s.commit()
    token = (await client.post(f"{CH}/{cid}/invite")).json()["url"].split("#/join/", 1)[1]
    r = await client.post(f"{CH}/join", json={"token": token}, headers=as_(BOB))
    assert r.status_code == 422 and r.json() == {"detail": "A channel has at most 50 people"}


async def test_joining_records_the_signed_in_caller_as_a_known_user(client, validator) -> None:
    cid = (await make(client))["id"]
    token = (await client.post(f"{CH}/{cid}/invite")).json()["url"].split("#/join/", 1)[1]
    r = await client.post(f"{CH}/join", json={"token": token}, headers=as_(BOB))
    assert r.status_code == 200
    assert {m["principal"]: m["name"] for m in r.json()["members"]} == {
        ALICE: "Alice Able", BOB: "Bob Basic"}


# --- messages (read-only here) -----------------------------------------------------

async def test_messages_are_listed_after_a_position(client) -> None:
    cid = (await make(client))["id"]
    async with SessionLocal() as s:
        s.add_all([ChatMessage(conversation_id=cid, position=p, role="user", content=f"m{p}",
                               author_kind="person", author=ALICE, author_name="Alice")
                   for p in (1, 2, 3)])
        await s.commit()
    r = await client.get(f"{CH}/{cid}/messages", params={"after": 1})
    assert r.status_code == 200 and [m["content"] for m in r.json()] == ["m2", "m3"]
    assert (await client.get(f"{CH}/{cid}/messages", params={"after": -1})).status_code == 422


async def test_without_a_public_base_the_invite_link_is_relative(client, monkeypatch) -> None:
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("A2A_PUBLIC_URL", raising=False)
    cid = (await make(client))["id"]
    assert (await client.post(f"{CH}/{cid}/invite")).json()["url"].startswith("/#/join/")



# --- review fixes (round 1) ----------------------------------------------------

async def test_a_reset_while_a_join_is_in_flight_refuses_the_join(client, monkeypatch) -> None:
    cid = (await make(client))["id"]
    token = (await client.post(f"{CH}/{cid}/invite")).json()["url"].split("#/join/", 1)[1]
    lookup = cs.channel_for_token

    async def lookup_then_reset(db, value):
        found = await lookup(db, value)
        async with SessionLocal() as other:
            await cs.reset_invite(other, cid, ALICE)
        return found

    monkeypatch.setattr(cs, "channel_for_token", lookup_then_reset)
    r = await client.post(f"{CH}/join", json={"token": token}, headers=as_(BOB))
    assert r.status_code == 404 and r.json() == {"detail": "No such channel"}
    assert (await client.get(f"{CH}/{cid}", headers=as_(BOB))).status_code == 404


async def test_a_member_whose_id_holds_a_slash_can_be_removed(client) -> None:
    odd = "tenant/sub@example.com"
    await known(odd)
    cid = (await make(client))["id"]
    assert (await client.post(f"{CH}/{cid}/members", json={"principal": odd})
            ).status_code == 200
    assert (await client.delete(f"{CH}/{cid}/members/{odd}")).status_code == 204
    members = (await client.get(f"{CH}/{cid}")).json()["members"]
    assert [m["principal"] for m in members] == [ALICE]


async def test_adding_to_a_deleted_channel_is_a_404(client) -> None:
    await known(BOB)
    cid = (await make(client))["id"]
    assert (await client.delete(f"{CH}/{cid}")).status_code == 204
    r = await client.post(f"{CH}/{cid}/members", json={"principal": BOB})
    assert r.status_code == 404
    async with SessionLocal() as s:
        assert (await s.execute(select(ChatChannelMember))).scalars().all() == []
