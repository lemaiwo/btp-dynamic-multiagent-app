"""Who reaches the inbox: the ``approver`` scope, ``require_approver``, the
approuter routes, the Origin check and ``approver`` of ``/chat/api/me``.

Run:  .venv/Scripts/python -m pytest tests/test_inbox_access.py -q
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import app as app_module  # noqa: E402
from agents import access, auth  # noqa: E402
from agents.auth import current_claims, current_jwt, current_principal  # noqa: E402
from agents.db import init_db  # noqa: E402
from agents.webchat import routes as chat_routes  # noqa: E402

APPROVER = "$XSAPPNAME.approver"
ADMIN = "$XSAPPNAME.admin"


def _xs() -> dict:
    return json.loads((ROOT / "xs-security.json").read_text(encoding="utf-8"))


def _routes() -> list[dict]:
    return json.loads((ROOT / "approuter" / "xs-app.json").read_text())["routes"]


# --------------------------------------------------------------------------
# xs-security.json
# --------------------------------------------------------------------------
def test_the_approver_scope_role_template_and_collection():
    xs = _xs()
    scopes = {s["name"]: s for s in xs["scopes"]}
    assert APPROVER in scopes
    assert "grant-as-authority-to-apps" not in scopes[APPROVER]
    templates = {t["name"]: t for t in xs["role-templates"]}
    assert templates["AgentApprover"]["scope-references"] == [APPROVER]
    collections = {c["name"]: c for c in xs["role-collections"]}
    assert collections["Agent Approver"]["role-template-references"] == [
        "$XSAPPNAME.AgentApprover"]
    # The own client is granted invoke only, never approver.
    assert xs["authorities"] == ["$XSAPPNAME.invoke"]
    # No other role template carries the approver scope.
    others = [t for name, t in templates.items()
              if name != "AgentApprover" and APPROVER in t["scope-references"]]
    assert others == []


# --------------------------------------------------------------------------
# approuter
# --------------------------------------------------------------------------
INBOX_ROUTES = {
    "^/inbox/api/(.*)$": "/inbox/api/$1",
    "^/inbox/?(\\?.*)?$": "/inbox$1",
    "^/static/(.*)$": "/static/$1",
}


def test_the_inbox_routes_need_approver_or_admin_before_the_catch_all():
    routes = _routes()
    sources = [r["source"] for r in routes]
    for source, target in INBOX_ROUTES.items():
        route = next(r for r in routes if r["source"] == source)
        assert route["target"] == target
        assert route["destination"] == "pydantic-agent-backend"
        assert route["authenticationType"] == "xsuaa"
        assert route["csrfProtection"] is False
        assert sources.index(source) < sources.index("^(.*)$")
    assert sorted(next(r for r in routes if r["source"] == "^/inbox/api/(.*)$")["scope"]) \
        == sorted([ADMIN, APPROVER])
    assert sorted(next(r for r in routes if r["source"] == "^/inbox/?(\\?.*)?$")["scope"]) \
        == sorted([ADMIN, APPROVER])
    # The page's scripts and styles: an approver without the user role reads them too.
    assert sorted(next(r for r in routes if r["source"] == "^/static/(.*)$")["scope"]) \
        == sorted([ADMIN, APPROVER, "$XSAPPNAME.user"])
    # The catch-all is unchanged.
    assert routes[-1]["source"] == "^(.*)$" and routes[-1]["scope"] == "$XSAPPNAME.user"


def _forwarded(url: str) -> tuple[str, str | None]:
    """The first approuter route whose ``source`` matches ``url`` (the
    approuter matches the path WITH its query string) and the path it
    forwards: ``target`` with ``$n`` replaced (an unmatched group is empty),
    or the URL itself for a route without a target."""
    for route in _routes():
        match = re.match(route["source"], url)
        if match is None:
            continue
        target = route.get("target")
        if target is None:
            return route["source"], url
        return route["source"], re.sub(
            r"\$(\d)", lambda m: match.group(int(m.group(1))) or "", target)
    raise AssertionError(f"no route for {url}")


@pytest.mark.parametrize("url, source, forwarded", [
    ("/inbox", "^/inbox/?(\\?.*)?$", "/inbox"),
    ("/inbox/", "^/inbox/?(\\?.*)?$", "/inbox"),
    ("/inbox?item=0f3a-1", "^/inbox/?(\\?.*)?$", "/inbox?item=0f3a-1"),
    ("/inbox/?item=0f3a-1", "^/inbox/?(\\?.*)?$", "/inbox?item=0f3a-1"),
    ("/inbox/api/items?status=decided", "^/inbox/api/(.*)$",
     "/inbox/api/items?status=decided"),
    ("/inbox/api/items/0f3a-1/decision", "^/inbox/api/(.*)$",
     "/inbox/api/items/0f3a-1/decision"),
    ("/static/inbox/inbox.js?v=2", "^/static/(.*)$", "/static/inbox/inbox.js?v=2"),
    # Not the inbox: the catch-all (user scope), untouched.
    ("/inboxes", "^(.*)$", "/inboxes"),
])
def test_an_inbox_url_with_or_without_a_query_reaches_its_route(url, source, forwarded):
    assert _forwarded(url) == (source, forwarded)


# --------------------------------------------------------------------------
# require_approver
# --------------------------------------------------------------------------
class _StubValidator:
    def __init__(self, tokens):
        self.tokens = tokens

    def validate(self, token):
        if token not in self.tokens:
            raise HTTPException(status_code=401, detail="Invalid token")
        return self.tokens[token]

    def has_scope(self, payload, scope):
        return scope in payload.get("scope", [])


TOKENS = {
    "approver": {"user_name": "ann", "grant_type": "authorization_code",
                 "scope": ["approver"]},
    "admin": {"user_name": "adam", "grant_type": "authorization_code", "scope": ["admin"]},
    "user": {"user_name": "uma", "grant_type": "authorization_code", "scope": ["user"]},
    "client": {"grant_type": "client_credentials", "client_id": "sb-x",
               "scope": ["approver", "admin"]},
    "anonymous": {"grant_type": "authorization_code", "sub": "s", "scope": ["approver"]},
}


@pytest.fixture
def validator(monkeypatch):
    v = _StubValidator(TOKENS)
    monkeypatch.setattr(auth, "get_validator", lambda: v)
    return v


@pytest.fixture(autouse=True)
def _no_bound_claims():
    t = current_claims.set(None)
    yield
    current_claims.reset(t)


def _req(token=None):
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({"type": "http", "headers": headers, "method": "GET",
                    "path": "/inbox/api/items"})


@pytest.mark.parametrize("token", ["approver", "admin"])
def test_an_approver_or_an_admin_passes(validator, token):
    assert auth.require_approver(_req(token))["user_name"] == TOKENS[token]["user_name"]


def test_a_user_without_the_role_is_403(validator):
    with pytest.raises(HTTPException) as e:
        auth.require_approver(_req("user"))
    assert (e.value.status_code, e.value.detail) == (403, "Approver scope required")


@pytest.mark.parametrize("token", ["client", "anonymous"])
def test_a_token_without_a_user_is_403(validator, token):
    with pytest.raises(HTTPException) as e:
        auth.require_approver(_req(token))
    assert (e.value.status_code, e.value.detail) == (403, "A signed-in user is required")
    assert "sb-x" not in str(e.value.detail)


def test_no_token_is_401(validator):
    with pytest.raises(HTTPException) as e:
        auth.require_approver(_req())
    assert e.value.status_code == 401


def test_no_validator_passes(monkeypatch):
    monkeypatch.setattr(auth, "get_validator", lambda: None)
    out = auth.require_approver(_req())
    assert out["user_name"] == "local-dev" and "approver" in out["scope"]


def test_is_approver(validator):
    assert access.is_approver(TOKENS["approver"]) is True
    assert access.is_approver(TOKENS["admin"]) is True
    assert access.is_approver(TOKENS["user"]) is False
    assert access.is_approver(None) is False


# --------------------------------------------------------------------------
# The Origin check of the middleware
# --------------------------------------------------------------------------
@pytest.fixture
async def app_client():
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c


async def test_a_cross_site_post_to_the_inbox_api_is_refused(app_client, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.example.com")
    r = await app_client.post(
        "/inbox/api/items/0000/decision", json={"decision": "approve"},
        headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
    )
    assert r.status_code == 403
    assert r.json() == {
        "detail": "Cross-site request refused: Origin does not match this app."}


async def test_a_same_origin_post_reaches_the_route(app_client, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.example.com")
    r = await app_client.post(
        "/inbox/api/items/0000/decision", json={"decision": "approve"},
        headers={"origin": "https://app.example.com", "sec-fetch-site": "same-origin"},
    )
    assert r.status_code == 404  # no such item: the route answered


# --------------------------------------------------------------------------
# /chat/api/me
# --------------------------------------------------------------------------
def _chat_app(claims: dict | None) -> Any:
    inner = FastAPI()
    inner.include_router(chat_routes.router)

    async def asgi(scope, receive, send):
        p = current_principal.set("uma@example.com")
        j = current_jwt.set("jwt")
        c = current_claims.set(claims)
        try:
            await inner(scope, receive, send)
        finally:
            current_principal.reset(p)
            current_jwt.reset(j)
            current_claims.reset(c)

    return asgi


@pytest.mark.parametrize("token, expected", [
    ("approver", True), ("admin", True), ("user", False)])
async def test_chat_me_says_approver(validator, token, expected):
    claims = {**TOKENS[token], "scope": [*TOKENS[token]["scope"], "user"]}
    async with AsyncClient(transport=ASGITransport(app=_chat_app(claims)),
                           base_url="http://test") as c:
        r = await c.get("/chat/api/me", headers={"authorization": "Bearer user"})
    assert r.status_code == 200
    assert r.json()["approver"] is expected


async def test_chat_me_says_approver_in_local_dev(monkeypatch):
    monkeypatch.setattr(auth, "get_validator", lambda: None)
    async with AsyncClient(transport=ASGITransport(app=_chat_app(None)),
                           base_url="http://test") as c:
        r = await c.get("/chat/api/me")
    assert r.json()["approver"] is True
