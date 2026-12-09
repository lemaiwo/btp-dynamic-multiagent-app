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
    assert templates["AgentJouleUser"]["scope-references"] == [
        "$XSAPPNAME.user",
        "$XSAPPNAME.joule",
    ]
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
