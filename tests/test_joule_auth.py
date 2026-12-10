"""The `joule` scope: xs-security.json, `require_joule`, `require_joule_user`.

`require_joule_user` guards the per-agent paths for agents made available to
Joule (the MCP server): a token with the scope must also stand for a
signed-in user, never a client-credentials (technical) token.

Run:  pytest tests/test_joule_auth.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException, Request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents import auth  # noqa: E402

USER_REQUIRED = "A signed-in user is required"


# --------------------------------------------------------------------------
# xs-security.json
# --------------------------------------------------------------------------
def _xs() -> dict:
    return json.loads((ROOT / "xs-security.json").read_text(encoding="utf-8"))


def test_joule_scope_is_declared():
    scopes = {s["name"]: s for s in _xs()["scopes"]}
    joule = scopes["$XSAPPNAME.joule"]
    assert joule["description"] == (
        "Ask agents exposed to SAP Joule as the signed-in user "
        "(Joule Work web and desktop)"
    )
    # A user scope: never granted to another application as an authority.
    assert "grant-as-authority-to-apps" not in joule


def test_joule_role_template():
    templates = {t["name"]: t for t in _xs()["role-templates"]}
    # joule ONLY, like AgentInvoker grants invoke only: the chat needs the
    # Agent User collection of its own.
    assert templates["AgentJouleUser"]["scope-references"] == ["$XSAPPNAME.joule"]
    assert "chat" in templates["AgentJouleUser"]["description"]
    assert "A2A" not in templates["AgentJouleUser"]["description"]


def test_joule_role_collection():
    collections = {c["name"]: c for c in _xs()["role-collections"]}
    joule = collections["Agent Joule User"]
    assert joule["role-template-references"] == ["$XSAPPNAME.AgentJouleUser"]
    assert "A2A" not in joule["description"]


def test_a2a_scope_unchanged():
    scopes = {s["name"]: s for s in _xs()["scopes"]}
    assert "$XSAPPNAME.a2a" in scopes
    templates = {t["name"]: t for t in _xs()["role-templates"]}
    assert templates["AgentA2AClient"]["scope-references"] == ["$XSAPPNAME.a2a"]


# --------------------------------------------------------------------------
# require_joule / require_joule_user
# --------------------------------------------------------------------------
class _StubValidator:
    """Maps bearer token -> claims; scopes are plain names."""

    def __init__(self, tokens):
        self.tokens = tokens

    def validate(self, token):
        if token not in self.tokens:
            raise HTTPException(status_code=401, detail="Invalid token")
        return self.tokens[token]

    def has_scope(self, payload, scope):
        return scope in payload.get("scope", [])


def _req(token=None):
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({"type": "http", "headers": headers, "method": "POST", "path": "/mcp/agents"})


@pytest.fixture(autouse=True)
def _no_bound_claims():
    t = auth.current_claims.set(None)
    yield
    auth.current_claims.reset(t)


@pytest.fixture
def validator(monkeypatch):
    v = _StubValidator({
        "user": {
            "user_name": "jane", "user_uuid": "u-1", "grant_type": "authorization_code",
            "scope": ["user", "joule"],
        },
        "user-uuid-only": {
            "user_uuid": "u-2",
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "scope": ["joule"],
        },
        "user-name-only": {"user_name": "jim", "scope": ["joule"]},
        "no-scope": {"user_name": "u", "user_uuid": "u-3", "scope": ["user"]},
        "technical": {
            "grant_type": "client_credentials", "client_id": "sb-x", "scope": ["joule"],
        },
        "technical-with-name": {
            "grant_type": "client_credentials", "user_name": "sneaky", "user_uuid": "u-9",
            "scope": ["joule"],
        },
        "anonymous": {"grant_type": "authorization_code", "sub": "s", "scope": ["joule"]},
        "blank-names": {"user_name": "", "user_uuid": "  ", "scope": ["joule"]},
    })
    monkeypatch.setattr(auth, "get_validator", lambda: v)
    return v


def test_require_joule_with_scope(validator):
    assert auth.require_joule(_req("user"))["user_name"] == "jane"


def test_require_joule_without_scope_is_403(validator):
    with pytest.raises(HTTPException) as e:
        auth.require_joule(_req("no-scope"))
    assert e.value.status_code == 403
    assert e.value.detail == "Joule scope required"


def test_require_joule_no_token_is_401(validator):
    with pytest.raises(HTTPException) as e:
        auth.require_joule(_req())
    assert e.value.status_code == 401


def test_require_joule_user_passes_a_user(validator):
    claims = auth.require_joule_user(_req("user"))
    assert claims["user_name"] == "jane"
    assert auth.require_joule_user(_req("user-uuid-only"))["user_uuid"] == "u-2"
    assert auth.require_joule_user(_req("user-name-only"))["user_name"] == "jim"


def test_require_joule_user_without_scope_is_403_scope(validator):
    with pytest.raises(HTTPException) as e:
        auth.require_joule_user(_req("no-scope"))
    assert e.value.status_code == 403
    assert e.value.detail == "Joule scope required"


@pytest.mark.parametrize("token", ["technical", "technical-with-name", "anonymous", "blank-names"])
def test_require_joule_user_refuses_non_users(validator, token):
    with pytest.raises(HTTPException) as e:
        auth.require_joule_user(_req(token))
    assert e.value.status_code == 403
    assert e.value.detail == USER_REQUIRED
    # Fixed text: nothing of the token or its claims is echoed.
    assert "sb-x" not in str(e.value.detail)
    assert "sneaky" not in str(e.value.detail)


def test_require_joule_user_checks_middleware_bound_claims(validator):
    t = auth.current_claims.set({"grant_type": "client_credentials", "scope": ["joule"]})
    try:
        with pytest.raises(HTTPException) as e:
            auth.require_joule_user(_req("user"))
        assert e.value.detail == USER_REQUIRED
    finally:
        auth.current_claims.reset(t)


def test_dev_mode_without_validator(monkeypatch):
    monkeypatch.setattr(auth, "get_validator", lambda: None)
    assert auth.require_joule(_req())["user_name"] == "local-dev"
    out = auth.require_joule_user(_req())
    assert out["user_name"] == "local-dev"
    assert "joule" in out["scope"]


# --- approuter routes of the MCP server (agents/joule_mcp.py) ---------------

def _approuter_routes():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "approuter" / "xs-app.json"
    return json.loads(path.read_text())["routes"]


def test_approuter_mcp_route_is_anonymous_before_catch_all():
    """The backend answers an unauthenticated request itself (the RFC 9728
    challenge) and validates the bearer token, the joule scope and the user;
    the approuter must not answer it or accept its own session cookie."""
    import re

    routes = _approuter_routes()
    idx = next(i for i, r in enumerate(routes) if r["source"] == "^/mcp/agents(/)?(\\?.*)?$")
    r = routes[idx]
    assert "target" not in r  # the original URL, query string included
    assert r["destination"] == "pydantic-agent-backend"
    assert r["authenticationType"] == "none"
    assert r["csrfProtection"] is False
    assert "scope" not in r
    assert idx < next(i for i, x in enumerate(routes) if x["source"] == "^(.*)$")
    # Exactly the two paths the app serves; nothing deeper.
    assert re.match(r["source"], "/mcp/agents") and re.match(r["source"], "/mcp/agents/")
    assert re.match(r["source"], "/mcp/agents?a=b") and re.match(r["source"], "/mcp/agents/?a=b")
    assert not re.match(r["source"], "/mcp/agents/x")
    assert not re.match(r["source"], "/mcp/agentsx")


def _anonymous_exact_routes():
    from agents import joule_mcp, joule_oauth

    return {
        r"^/\.well-known/oauth-protected-resource/mcp/agents(\?.*)?$": joule_mcp.METADATA_PATH,
        r"^/\.well-known/oauth-authorization-server(\?.*)?$": joule_oauth.AS_METADATA_PATH,
        r"^/mcp/oauth/register(\?.*)?$": joule_oauth.REGISTER_PATH,
        r"^/mcp/oauth/authorize(\?.*)?$": joule_oauth.AUTHORIZE_PATH,
        r"^/mcp/oauth/token(\?.*)?$": joule_oauth.TOKEN_PATH,
        r"^/mcp/oauth/callback(\?.*)?$": joule_oauth.CALLBACK_PATH,
    }


def test_approuter_oauth_routes_are_anonymous_and_exact():
    import re

    routes = _approuter_routes()
    catch_all = next(i for i, x in enumerate(routes) if x["source"] == "^(.*)$")
    for source, path in _anonymous_exact_routes().items():
        idx = next(i for i, r in enumerate(routes) if r["source"] == source)
        r = routes[idx]
        assert r["authenticationType"] == "none", source
        assert r["csrfProtection"] is False, source
        assert "scope" not in r, source
        assert "target" not in r, source  # forwarded as sent, query included
        assert r["destination"] == "pydantic-agent-backend", source
        assert idx < catch_all, source
        assert re.match(source, path)
        assert re.match(source, path + "?a=b&c=d")
        assert not re.match(source, path + "x")
        assert not re.match(source, path + "/x")
        assert not re.match(source, path + "x?a=b")
    # The dots are escaped: no look-alike path is routed anonymously.
    assert not any(re.match(s, "/Xwell-known/oauth-authorization-server")
                   for s in _anonymous_exact_routes())


def test_approuter_first_match_for_query_urls_is_the_anonymous_route():
    """@sap/approuter matches `source` against the URL WITH its query string
    (seen on a landscape): a route without `(\\?.*)?` sends the OAuth redirect
    to the catch-all, i.e. the approuter login page."""
    import re

    routes = _approuter_routes()
    for url in ("/mcp/oauth/authorize?response_type=code&client_id=c",
                "/mcp/oauth/callback?code=c&state=s",
                "/mcp/agents?x=1"):
        first = next(r for r in routes if re.search(r["source"], url))
        assert first["authenticationType"] == "none", url
        assert first["source"] != "^(.*)$", url
