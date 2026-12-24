"""Connector library, task 3: the user's connector routes
(``/chat/api/my/connectors...``, ``agents/connectors/user_routes.py``) and
``connectors`` of ``GET /chat/api/me``.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_user_routes.py -q
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from agents import auth  # noqa: E402
from agents.auth import (  # noqa: E402
    current_base_url,
    current_claims,
    current_jwt,
    current_principal,
)
from agents.connectors import store as cs  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatUserConnector,
    Connector,
    McpOAuthState,
    McpOAuthToken,
    SessionLocal,
    get_user_token,
    init_db,
    upsert_user_token,
)
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import routes, run  # noqa: E402

TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "11111111-2222-3333-4444-555555555555"
OTHER_CLIENT = "66666666-2222-3333-4444-555555555555"
SECRET = "S3cr3t~value.xyz"
ALICE = "alice@example.com"
BOB = "bob@example.com"
ADMIN = "admin@example.com"
API = "/chat/api/my/connectors"
MCP_URL = "https://mcp.example.com/mcp"
CONVERSATION = "99999999-0000-0000-0000-000000000000"

# Principals whose token form (raw) and row form (``webchat.store.caller()``)
# differ: a short one that looks like a digest key, and one too long to fit.
PREFIXED = "sha256:not-a-digest@example.com"
LONG = "x" * 300 + "@example.com"

DEV = ["user", "developer"]
CLAIMS: dict[str, dict[str, Any]] = {
    ALICE: {"user_name": ALICE, "email": ALICE, "scope": DEV},
    BOB: {"user_name": BOB, "email": BOB, "scope": ["user"]},
    "robot": {"client_id": "sb-robot", "grant_type": "client_credentials", "scope": DEV},
    PREFIXED: {"user_name": PREFIXED, "scope": DEV},
    LONG: {"user_name": LONG, "scope": DEV},
}


class FakeValidator:
    def has_scope(self, payload: dict[str, Any], scope: str) -> bool:
        return scope in (payload.get("scope") or [])


def bound_app() -> Any:
    inner = FastAPI()
    inner.include_router(routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        user = dict(scope["headers"]).get(b"x-test-user", ALICE.encode()).decode()
        tokens = [current_principal.set(user), current_jwt.set(f"jwt-of-{user}"),
                  current_claims.set(CLAIMS.get(user)),
                  current_base_url.set("https://app.example.com")]
        try:
            await inner(scope, receive, send)
        finally:
            for var, tok in zip((current_principal, current_jwt, current_claims,
                                 current_base_url), tokens):
                var.reset(tok)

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


@pytest.fixture(autouse=True)
async def _clean(monkeypatch: pytest.MonkeyPatch) -> Any:
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.setenv("MCP_URL_ALLOWLIST", ".example.com")
    monkeypatch.delenv("CHAT_CONNECTORS", raising=False)
    monkeypatch.setenv("AICORE_AVAILABLE_MODELS", "model-a")
    monkeypatch.setattr(run, "catalog", run.ModelCatalog())
    await init_db()

    async def wipe() -> None:
        async with SessionLocal() as s:
            for model in (ChatConfirmation, ChatUserConnector, Connector, McpOAuthToken,
                          McpOAuthState, AgentConfig):
                await s.execute(delete(model))
            await s.commit()

    await wipe()
    yield
    await wipe()
    auth._validator, auth._validator_checked = saved


def mail(slug: str = "work_mail", client_id: str = CLIENT, **extra: Any) -> dict[str, Any]:
    data = {"slug": slug, "type": "outlook_mail", "name": "Work mail",
            "description": "Your mailbox", "enabled": True, "audience": "everyone",
            "config": {"tenant": TENANT, "client_id": client_id, "allow_send": True},
            "secret": {"client_secret": SECRET}}
    data.update(extra)
    return data


def calendar(**extra: Any) -> dict[str, Any]:
    data = {"slug": "calendar", "type": "outlook_calendar", "name": "Calendar",
            "description": "", "enabled": True, "audience": "everyone",
            "config": {"tenant": TENANT, "client_id": CLIENT},
            "secret": {"client_secret": SECRET}}
    data.update(extra)
    return data


async def create(data: dict[str, Any]) -> Connector:
    async with SessionLocal() as s:
        return await cs.create_connector(s, data, principal=ADMIN)


async def enable(user: str, row: Connector) -> None:
    async with SessionLocal() as s:
        await cs.set_user_enabled(s, user, row.id, True, advanced=True)


async def token(user: str, key: str) -> None:
    async with SessionLocal() as s:
        await upsert_user_token(s, user_id=user, server_key=key, access_token="tok",
                                refresh_token="r", scope=None,
                                expires_at=datetime.now(timezone.utc) + timedelta(hours=1))


async def pending(user: str, connector: Connector) -> str:
    async with SessionLocal() as s:
        row = ChatConfirmation(principal=user, conversation_id=CONVERSATION,
                               connector_id=connector.id, action="mail_send", args_json="{}",
                               digest="0" * 64,
                               expires_at=datetime.now(timezone.utc) + timedelta(minutes=30))
        s.add(row)
        await s.commit()
        return row.id


# ---------------------------------------------------------------------------
# /me and the switch
# ---------------------------------------------------------------------------
async def test_me_says_connectors(client: AsyncClient,
                                  monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await client.get("/chat/api/me")).json()["connectors"] is True
    monkeypatch.setenv("CHAT_CONNECTORS", "0")
    assert (await client.get("/chat/api/me")).json()["connectors"] is False


async def test_every_route_is_404_when_switched_off(
        client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await create(mail())
    monkeypatch.setenv("CHAT_CONNECTORS", "0")
    for method, path, body in (("GET", API, None), ("PUT", f"{API}/{m.id}", {"enabled": True}),
                               ("GET", f"{API}/{m.id}/sign-in", None),
                               ("DELETE", f"{API}/{m.id}/sign-in", None)):
        r = await client.request(method, path, json=body)
        assert r.status_code == 404, (method, path)
    async with SessionLocal() as s:
        assert await cs.user_enabled_ids(s, ALICE) == set()


# ---------------------------------------------------------------------------
# The list and enabling
# ---------------------------------------------------------------------------
async def test_the_list(client: AsyncClient, validator: None) -> None:
    m = await create(mail())
    c = await create(calendar(audience="advanced"))
    await create(mail("off", client_id=OTHER_CLIENT, enabled=False))
    r = await client.get(API, headers=as_(ALICE))
    assert r.status_code == 200
    body = r.json()
    assert body["limits"] == {"enabled": 10}
    assert [i["id"] for i in body["connectors"]] == [c.id, m.id]  # by slug
    first = body["connectors"][1]
    assert first == {"id": m.id, "slug": "work_mail", "type": "outlook_mail",
                     "connector_type": "outlook_mail",
                     "name": "Work mail", "description": "Your mailbox",
                     "audience": "everyone", "kind": "personal", "enabled": False,
                     "status": "not_enabled", "account": None, "shares_sign_in": [c.id]}
    # A basic caller does not see the advanced entry, nor that it shares the sign-in.
    basic = (await client.get(API, headers=as_(BOB))).json()["connectors"]
    assert [i["id"] for i in basic] == [m.id] and basic[0]["shares_sign_in"] == []


async def test_enable_and_disable(client: AsyncClient) -> None:
    m = await create(mail())
    r = await client.put(f"{API}/{m.id}", json={"enabled": True})
    assert r.status_code == 200
    assert r.json()["enabled"] is True and r.json()["status"] == "needs_sign_in"
    r = await client.put(f"{API}/{m.id}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["status"] == "not_enabled"
    async with SessionLocal() as s:
        assert await cs.user_enabled_ids(s, ALICE) == set()


async def test_enable_refusals(client: AsyncClient, validator: None) -> None:
    m = await create(mail())
    adv = await create(calendar(audience="advanced"))
    for body in ({"enabled": "true"}, {"enabled": 1}, {}, {"enabled": True, "x": 1}, [True]):
        r = await client.put(f"{API}/{m.id}", json=body)
        assert r.status_code == 422, body
        assert '"input"' not in r.text
    for cid in ("unknown", adv.id):
        r = await client.put(f"{API}/{cid}", json={"enabled": True}, headers=as_(BOB))
        assert r.status_code == 404 and r.json() == {"detail": "No such connector"}
    # The advanced caller may.
    r = await client.put(f"{API}/{adv.id}", json={"enabled": True}, headers=as_(ALICE))
    assert r.status_code == 200


async def test_the_limit_of_ten(client: AsyncClient) -> None:
    rows = [await create(mail(f"mail_{i}", client_id=f"{i:08d}-2222-3333-4444-555555555555"))
            for i in range(11)]
    for row in rows[:10]:
        assert (await client.put(f"{API}/{row.id}", json={"enabled": True})).status_code == 200
    r = await client.put(f"{API}/{rows[10].id}", json={"enabled": True})
    assert r.status_code == 409
    assert r.json() == {"detail": "You can enable at most 10 connectors"}


# ---------------------------------------------------------------------------
# Sign-in
# ---------------------------------------------------------------------------
async def test_sign_in_redirects_with_a_state_bound_to_the_caller(client: AsyncClient) -> None:
    m = await create(mail())
    await create(calendar())
    await enable(ALICE, m)
    r = await client.get(f"{API}/{m.id}/sign-in")
    assert r.status_code == 302
    url = urlparse(r.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize")
    query = parse_qs(url.query)
    assert query["client_id"] == [CLIENT]
    assert query["redirect_uri"] == ["https://app.example.com/oauth/callback"]
    assert "Calendars.ReadWrite" in query["scope"][0].split()
    assert query["code_challenge_method"] == ["S256"]
    assert SECRET not in r.headers["location"]
    async with SessionLocal() as s:
        state = (await s.execute(select(McpOAuthState))).scalar_one()
    assert state.state == query["state"][0]
    assert state.user_id == ALICE and state.server_key == cs.sign_in_key_of(m)


async def test_an_mcp_entry_signs_in_by_its_url(client: AsyncClient) -> None:
    manual = {"authorize_url": "https://login.example.com/authorize",
              "token_url": "https://login.example.com/token", "client_id": "app",
              "scope": "read"}
    row = await create({"slug": "tickets", "type": "mcp", "name": "Tickets",
                        "description": "", "enabled": True, "audience": "everyone",
                        "config": {"url": MCP_URL, "auth_mode": "oauth2", "oauth": manual},
                        "secret": {"client_secret": SECRET}})
    await enable(ALICE, row)
    r = await client.get(f"{API}/{row.id}/sign-in")
    assert r.status_code == 302
    assert r.headers["location"].startswith("https://login.example.com/authorize?")
    async with SessionLocal() as s:
        state = (await s.execute(select(McpOAuthState))).scalar_one()
    assert state.server_key == cs.sign_in_key_of(row)


def page_says(r: Any, text: str) -> bool:
    return r.status_code == 400 and text in r.text and "text/html" in r.headers["content-type"]


async def test_sign_in_refusals(client: AsyncClient, validator: None) -> None:
    m = await create(mail())
    adv = await create(calendar(audience="advanced"))
    shared = await create({"slug": "shared_one", "type": "mcp", "name": "Shared",
                           "description": "", "enabled": True, "audience": "everyone",
                           "config": {"url": MCP_URL, "auth_mode": "destination",
                                      "destination": "D"}})
    for cid in ("unknown-id", adv.id):
        r = await client.get(f"{API}/{cid}/sign-in", headers=as_(BOB))
        assert page_says(r, "This connector is not available.")
    r = await client.get(f"{API}/{m.id}/sign-in", headers=as_(BOB))
    assert page_says(r, "Enable the connector first.")
    await enable(BOB, shared)
    r = await client.get(f"{API}/{shared.id}/sign-in", headers=as_(BOB))
    assert page_says(r, "This connector needs no sign-in.")
    await enable("robot", m)
    r = await client.get(f"{API}/{m.id}/sign-in", headers=as_("robot"))
    assert page_says(r, "A signed-in user is required.")
    async with SessionLocal() as s:
        assert (await s.execute(select(McpOAuthState))).first() is None


async def test_a_sign_in_that_cannot_start_is_a_fixed_page(
        client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await create(mail())
    await enable(ALICE, m)
    from agents import oauth2

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"secret {SECRET}")

    monkeypatch.setattr(oauth2, "begin_authorization", boom)
    r = await client.get(f"{API}/{m.id}/sign-in")
    assert page_says(r, "The sign-in could not be started.") and SECRET not in r.text


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------
async def test_disconnect_deletes_only_that_key_and_expires_pending_cards(
        client: AsyncClient) -> None:
    m = await create(mail())
    c = await create(calendar())
    other = await create(mail("other", client_id=OTHER_CLIENT))
    key, other_key = cs.sign_in_key_of(m), cs.sign_in_key_of(other)
    for user in (ALICE, BOB):
        await token(user, key)
    await token(ALICE, other_key)
    mine_mail, mine_cal = await pending(ALICE, m), await pending(ALICE, c)
    mine_other, bobs = await pending(ALICE, other), await pending(BOB, m)
    r = await client.delete(f"{API}/{m.id}/sign-in")
    assert r.status_code == 200
    assert sorted(r.json()["disconnected"]) == sorted([m.id, c.id])
    async with SessionLocal() as s:
        assert await get_user_token(s, ALICE, key) is None
        assert await get_user_token(s, BOB, key) is not None
        assert await get_user_token(s, ALICE, other_key) is not None
        rows = {row.id: row for row in (await s.execute(select(ChatConfirmation))).scalars()}
    for cid in (mine_mail, mine_cal):
        assert (rows[cid].status, rows[cid].outcome_code) == ("expired", "disconnected")
        assert rows[cid].decided_at is not None
    for cid in (mine_other, bobs):
        assert rows[cid].status == "pending"
    # Idempotent; and the list says so.
    assert (await client.delete(f"{API}/{m.id}/sign-in")).status_code == 200
    items = {i["id"]: i for i in (await client.get(API)).json()["connectors"]}
    assert items[m.id]["status"] == "not_enabled"


async def test_disconnect_refusals(client: AsyncClient, validator: None) -> None:
    adv = await create(calendar(audience="advanced"))
    for cid in ("unknown-id", adv.id):
        r = await client.delete(f"{API}/{cid}/sign-in", headers=as_(BOB))
        assert r.status_code == 404 and r.json() == {"detail": "No such connector"}
    shared = await create({"slug": "shared_one", "type": "mcp", "name": "Shared",
                           "description": "", "enabled": True, "audience": "everyone",
                           "config": {"url": MCP_URL, "auth_mode": "destination",
                                      "destination": "D"}})
    r = await client.delete(f"{API}/{shared.id}/sign-in")
    assert r.status_code == 200 and r.json() == {"disconnected": []}


async def admin_off(row: Connector) -> None:
    async with SessionLocal() as s:
        current = await cs.get_connector(s, row.id)
        await cs.update_connector(s, row.id, {
            "name": current.name, "description": current.description, "enabled": False,
            "audience": current.audience, "config": cs.config_of(current)}, principal=ADMIN)


async def test_an_enablement_no_longer_offered_is_listed_unavailable_and_removable(
        client: AsyncClient, validator: None) -> None:
    m = await create(mail())
    adv = await create(calendar(audience="advanced"))
    await enable(BOB, m)
    await enable(BOB, adv)  # enabled while Bob still had advanced access
    await token(BOB, cs.sign_in_key_of(m))
    await admin_off(m)
    items = {i["id"]: i for i in (await client.get(API, headers=as_(BOB))).json()["connectors"]}
    assert set(items) == {m.id, adv.id}
    for cid in (m.id, adv.id):
        assert items[cid]["status"] == "unavailable" and items[cid]["enabled"] is True
        assert items[cid]["account"] is None and items[cid]["shares_sign_in"] == []
    # No sign-in, no enabling again; removing and disconnecting always work.
    r = await client.get(f"{API}/{m.id}/sign-in", headers=as_(BOB))
    assert page_says(r, "This connector is not available.")
    r = await client.put(f"{API}/{m.id}", json={"enabled": True}, headers=as_(BOB))
    assert r.status_code == 404
    r = await client.delete(f"{API}/{m.id}/sign-in", headers=as_(BOB))
    assert r.status_code == 200 and r.json() == {"disconnected": []}
    async with SessionLocal() as s:
        assert await get_user_token(s, BOB, cs.sign_in_key_of(m)) is None
    r = await client.put(f"{API}/{m.id}", json={"enabled": False}, headers=as_(BOB))
    assert r.status_code == 200
    assert (r.json()["enabled"], r.json()["status"]) == (False, "unavailable")
    r = await client.put(f"{API}/{adv.id}", json={"enabled": False}, headers=as_(BOB))
    assert r.status_code == 200
    assert (await client.get(API, headers=as_(BOB))).json()["connectors"] == []
    # Nothing left to remove: 404.
    r = await client.put(f"{API}/{m.id}", json={"enabled": False}, headers=as_(BOB))
    assert r.status_code == 404


async def statuses() -> dict[str, tuple[str, str | None]]:
    async with SessionLocal() as s:
        return {row.id: (row.status, row.outcome_code)
                for row in (await s.execute(select(ChatConfirmation))).scalars()}


EXPIRED = ("expired", "disconnected")
PENDING = ("pending", None)


async def test_switching_off_expires_the_callers_pending_cards_of_that_connector(
        client: AsyncClient) -> None:
    m = await create(mail())
    c = await create(calendar())  # shares the sign-in of m
    for user in (ALICE, BOB):
        await enable(user, m)
    await enable(ALICE, c)
    await token(ALICE, cs.sign_in_key_of(m))
    mine, mine_cal, bobs = await pending(ALICE, m), await pending(ALICE, c), await pending(BOB, m)
    # Enabling again expires nothing.
    assert (await client.put(f"{API}/{m.id}", json={"enabled": True})).status_code == 200
    assert (await statuses())[mine] == PENDING
    r = await client.put(f"{API}/{m.id}", json={"enabled": False})
    assert r.status_code == 200
    rows = await statuses()
    assert rows[mine] == EXPIRED
    assert rows[mine_cal] == PENDING and rows[bobs] == PENDING
    async with SessionLocal() as s:  # switching off is no disconnect: the sign-in stays
        assert await get_user_token(s, ALICE, cs.sign_in_key_of(m)) is not None


async def test_a_refused_switch_off_expires_nothing(client: AsyncClient,
                                                   validator: None) -> None:
    adv = await create(calendar(audience="advanced"))
    held = await pending(BOB, adv)
    r = await client.put(f"{API}/{adv.id}", json={"enabled": False}, headers=as_(BOB))
    assert r.status_code == 404
    assert (await statuses())[held] == PENDING


async def test_removing_an_unavailable_connector_expires_its_pending_cards(
        client: AsyncClient) -> None:
    m = await create(mail())
    await enable(BOB, m)
    held = await pending(BOB, m)
    await admin_off(m)
    r = await client.put(f"{API}/{m.id}", json={"enabled": False}, headers=as_(BOB))
    assert r.status_code == 200 and r.json()["status"] == "unavailable"
    assert (await statuses())[held] == EXPIRED


async def test_switch_off_and_disconnect_use_expire_pending_in_their_transaction(
        client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from agents.connectors import confirm_outcomes

    m = await create(mail())
    c = await create(calendar())
    await enable(ALICE, m)
    await token(ALICE, cs.sign_in_key_of(m))
    calls: list[dict[str, Any]] = []
    real = confirm_outcomes.expire_pending

    async def spy(db: Any, **kwargs: Any) -> int:
        calls.append(kwargs)
        return await real(db, **kwargs)

    monkeypatch.setattr(confirm_outcomes, "expire_pending", spy)
    assert (await client.delete(f"{API}/{m.id}/sign-in")).status_code == 200
    assert (await client.put(f"{API}/{m.id}", json={"enabled": False})).status_code == 200
    assert [(sorted(k["connector_ids"]), k["principal"], k["outcome"], k["commit"])
            for k in calls] == [
        (sorted([m.id, c.id]), ALICE, "disconnected", False),
        ([m.id], ALICE, "disconnected", False)]


async def test_a_disconnect_whose_expiry_fails_keeps_the_sign_in(
        client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from agents.connectors import confirm_outcomes

    m = await create(mail())
    await token(ALICE, cs.sign_in_key_of(m))
    held = await pending(ALICE, m)

    async def boom(db: Any, **kwargs: Any) -> int:
        raise RuntimeError("database gone")

    monkeypatch.setattr(confirm_outcomes, "expire_pending", boom)
    with pytest.raises(RuntimeError):
        await client.delete(f"{API}/{m.id}/sign-in")
    async with SessionLocal() as s:
        assert await get_user_token(s, ALICE, cs.sign_in_key_of(m)) is not None
    assert (await statuses())[held] == PENDING


# ---------------------------------------------------------------------------
# One principal form for sign-in and tokens (signin.token_owner)
# ---------------------------------------------------------------------------
async def test_sign_in_and_tokens_use_the_raw_principal(client: AsyncClient) -> None:
    from agents.notifications import principal_key

    assert principal_key(PREFIXED) != PREFIXED  # the row form is a digest here
    m = await create(mail())
    assert (await client.put(f"{API}/{m.id}", json={"enabled": True},
                             headers=as_(PREFIXED))).status_code == 200
    r = await client.get(f"{API}/{m.id}/sign-in", headers=as_(PREFIXED))
    assert r.status_code == 302
    async with SessionLocal() as s:
        state = (await s.execute(select(McpOAuthState))).scalar_one()
        assert state.user_id == PREFIXED  # what /oauth/callback compares with
        assert await cs.user_enabled_ids(s, principal_key(PREFIXED)) == {m.id}
    key = cs.sign_in_key_of(m)
    await token(PREFIXED, key)  # where the callback stores it
    items = (await client.get(API, headers=as_(PREFIXED))).json()["connectors"]
    assert items[0]["status"] == "connected"
    held = await pending(principal_key(PREFIXED), m)  # confirmations: the row form
    r = await client.delete(f"{API}/{m.id}/sign-in", headers=as_(PREFIXED))
    assert r.status_code == 200
    async with SessionLocal() as s:
        assert await get_user_token(s, PREFIXED, key) is None
    assert (await statuses())[held] == EXPIRED


async def test_a_principal_too_long_cannot_sign_in(client: AsyncClient) -> None:
    from agents.notifications import principal_key

    m = await create(mail())
    assert (await client.put(f"{API}/{m.id}", json={"enabled": True},
                             headers=as_(LONG))).status_code == 200
    r = await client.get(f"{API}/{m.id}/sign-in", headers=as_(LONG))
    assert page_says(r, "Your user id is too long to sign in to a connector.")
    assert LONG not in r.text
    async with SessionLocal() as s:
        assert (await s.execute(select(McpOAuthState))).first() is None
    # A token under the row form is never read as this user's sign-in.
    key = cs.sign_in_key_of(m)
    await token(principal_key(LONG), key)
    items = (await client.get(API, headers=as_(LONG))).json()["connectors"]
    assert items[0]["status"] == "needs_sign_in" and items[0]["account"] is None
    # Disconnect still expires the caller's cards and touches no token.
    held = await pending(principal_key(LONG), m)
    r = await client.delete(f"{API}/{m.id}/sign-in", headers=as_(LONG))
    assert r.status_code == 200 and r.json() == {"disconnected": [m.id]}
    assert (await statuses())[held] == EXPIRED
    async with SessionLocal() as s:
        assert await get_user_token(s, principal_key(LONG), key) is not None


async def test_unavailable_enablements_count_against_the_limit(client: AsyncClient) -> None:
    rows = [await create(mail(f"mail_{i}", client_id=f"{i:08d}-2222-3333-4444-555555555555"))
            for i in range(11)]
    for row in rows[:10]:
        await enable(ALICE, row)
    await admin_off(rows[0])
    r = await client.put(f"{API}/{rows[10].id}", json={"enabled": True})
    assert r.status_code == 409
    assert (await client.put(f"{API}/{rows[0].id}", json={"enabled": False})).status_code == 200
    assert (await client.put(f"{API}/{rows[10].id}", json={"enabled": True})).status_code == 200
