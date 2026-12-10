"""The OAuth authorization-server facade of the Joule Work MCP server
(``agents/joule_oauth.py``), stateless: every value it hands out is a signed
envelope.

XSUAA is faked with ``httpx.MockTransport``; the app's validator with a stub
that maps a token to its claims. Covered: the RFC 8414 metadata (with RFC
9207's ``iss``), the RFC 9728 metadata naming the facade, registration behind
the redirect allow-list (https, loopback, custom schemes), stateless client
ids with a TTL, the approval page and its cookie binding, the exact XSUAA
redirect (narrowed scope, the client's challenge, a ``+``-free state), the
callback (browser binding, tampered / expired state, XSUAA error), the token
endpoint (code envelope, the access-token check, refresh envelopes bound to
the client), that nothing a caller sent is echoed, and that without XSUAA
everything is 404.

Run:  pytest tests/test_joule_oauth.py
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402

import app as app_module  # noqa: E402
from agents import auth, joule_mcp, joule_oauth  # noqa: E402

BASE = "https://agents.example.test"
UAA = "https://tenant.authentication.example.test"
XSAPP = "agents!t1"
CLIENT_REDIRECT = "https://client.example.test/oauth/callback"
CREDS = {"url": UAA, "clientid": "sb-agents!t1", "clientsecret": "s3cret-binding-value",
         "xsappname": XSAPP}

USER_CLAIMS = {"user_name": "jane", "user_uuid": "u-1", "grant_type": "authorization_code",
               "scope": [f"{XSAPP}.joule", "openid"]}
TOKENS: dict[str, dict[str, Any]] = {
    "at-user": USER_CLAIMS,
    "at-user-2": USER_CLAIMS,
    "at-no-joule": {"user_name": "nina", "user_uuid": "u-3", "scope": ["openid"]},
    "at-technical": {"grant_type": "client_credentials", "client_id": "sb-x",
                     "scope": [f"{XSAPP}.joule"]},
}


class _StubValidator:
    uaa_url = UAA

    def validate(self, token: str) -> dict[str, Any]:
        if token not in TOKENS:
            raise HTTPException(status_code=401, detail="Invalid token")
        return TOKENS[token]

    def has_scope(self, payload: dict[str, Any], scope: str) -> bool:
        return f"{XSAPP}.{scope}" in (payload.get("scope") or [])


class FakeUaa:
    """The token endpoint of XSUAA: answers from ``self.answer``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: tuple[int, dict[str, Any]] = (
            200, {"access_token": "at-user", "refresh_token": "rt-1", "expires_in": 3600,
                  "token_type": "bearer", "scope": "everything", "id_token": "idt"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.answer
        return httpx.Response(status, json=body)


@pytest.fixture
def uaa(monkeypatch):
    monkeypatch.setattr(auth, "_validator", _StubValidator())
    monkeypatch.setattr(auth, "_validator_checked", True)
    monkeypatch.setattr(auth, "get_xsuaa_credentials", lambda: dict(CREDS))
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv(joule_oauth.REDIRECT_ENV,
                       f"{CLIENT_REDIRECT}, https://other.example.test/cb/*, http://localhost:*")
    monkeypatch.delenv(joule_oauth.SIGNING_SECRET_ENV, raising=False)
    monkeypatch.delenv(joule_oauth.DCR_TTL_ENV, raising=False)
    fake = FakeUaa()
    monkeypatch.setattr(joule_oauth, "_transport", httpx.MockTransport(fake.handler))
    return fake


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(app_module.JWTBindingMiddleware)
    joule_oauth.install(app)
    joule_mcp.install(app)
    return app


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url=BASE)


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


VERIFIER = "v" * 50
CHALLENGE = _challenge(VERIFIER)


def _q(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


async def _register(http, uris=(CLIENT_REDIRECT,)) -> httpx.Response:
    return await http.post(joule_oauth.REGISTER_PATH, json={"redirect_uris": list(uris),
                                                           "client_name": "Joule"})


async def _client_id(http, uris=(CLIENT_REDIRECT,)) -> str:
    r = await _register(http, uris)
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def _authz_params(client_id: str, **over) -> dict[str, str]:
    p = {"response_type": "code", "client_id": client_id, "redirect_uri": CLIENT_REDIRECT,
         "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "client-st"}
    p.update(over)
    return {k: v for k, v in p.items() if v is not None}


async def _authorize(http, client_id: str, **over) -> httpx.Response:
    return await http.get(joule_oauth.AUTHORIZE_PATH, params=_authz_params(client_id, **over))


_INPUT = re.compile(r'<input type="hidden" name="([^"]*)" value="([^"]*)">')


def _fields(page: str) -> dict[str, str]:
    return {html.unescape(k): html.unescape(v) for k, v in _INPUT.findall(page)}


async def _consent(http, client_id: str, action: str = "approve", origin: str = BASE,
                   **over) -> httpx.Response:
    page = await _authorize(http, client_id, **over)
    assert page.status_code == 200, page.text
    form = _fields(page.text)
    form["consent_action"] = action
    return await http.post(joule_oauth.AUTHORIZE_PATH, data=form, headers={"Origin": origin})


async def _to_xsuaa(http, client_id: str, **over) -> str:
    """The URL the approval sends the browser to (XSUAA's authorize)."""
    r = await _consent(http, client_id, **over)
    assert r.status_code == 303, r.text
    return r.headers["location"]


async def _through_callback(http, client_id: str, uaa_code: str = "uaa-code") -> str:
    """approve -> XSUAA (faked) -> callback; the code handed to the client."""
    our_state = _q(await _to_xsuaa(http, client_id))["state"][0]
    cb = await http.get(joule_oauth.CALLBACK_PATH, params={"state": our_state, "code": uaa_code})
    assert cb.status_code == 302, cb.text
    loc = cb.headers["location"]
    assert loc.startswith(CLIENT_REDIRECT + "?")
    q = _q(loc)
    assert q["state"] == ["client-st"]
    assert q["iss"] == [BASE]
    return q["code"][0]


async def _token(http, **form) -> httpx.Response:
    return await http.post(joule_oauth.TOKEN_PATH, data=form)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------
async def test_authorization_server_metadata(uaa):
    async with _http() as http:
        r = await http.get(joule_oauth.AS_METADATA_PATH)
        suffixed = await http.get(joule_oauth.AS_METADATA_PATH + "/mcp/agents")
    assert r.status_code == 200
    assert r.json() == {
        "issuer": BASE,
        "authorization_endpoint": BASE + "/mcp/oauth/authorize",
        "token_endpoint": BASE + "/mcp/oauth/token",
        "registration_endpoint": BASE + "/mcp/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [f"{XSAPP}.joule", "openid"],
        "authorization_response_iss_parameter_supported": True,
    }
    assert suffixed.status_code == 404


async def test_metadata_base_never_from_headers(uaa, monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL")
    monkeypatch.delenv("A2A_PUBLIC_URL", raising=False)
    monkeypatch.setattr(auth, "auth_enforced", lambda: True)
    async with _http() as http:
        r = await http.get(joule_oauth.AS_METADATA_PATH,
                           headers={"X-Forwarded-Host": "evil.example.test"})
    assert r.status_code == 404
    assert "evil" not in r.text


async def test_protected_resource_metadata_names_the_facade(uaa):
    async with _http() as http:
        r = await http.get(joule_mcp.METADATA_PATH)
    assert r.status_code == 200
    assert r.json()["authorization_servers"] == [BASE]
    assert r.json()["resource"] == BASE + "/mcp/agents"


async def test_without_xsuaa_everything_is_404(uaa, monkeypatch):
    monkeypatch.setattr(auth, "get_xsuaa_credentials", lambda: None)
    async with _http() as http:
        for path in (joule_oauth.AS_METADATA_PATH, joule_oauth.AUTHORIZE_PATH,
                     joule_oauth.CALLBACK_PATH):
            assert (await http.get(path)).status_code == 404, path
        for path in (joule_oauth.REGISTER_PATH, joule_oauth.TOKEN_PATH,
                     joule_oauth.AUTHORIZE_PATH):
            assert (await http.post(path, json={})).status_code == 404, path
        # The protected-resource metadata keeps the local behaviour.
        r = await http.get(joule_mcp.METADATA_PATH)
    assert r.json()["authorization_servers"] == [UAA]


async def test_short_signing_secret_disables_the_facade(uaa, monkeypatch):
    monkeypatch.setenv(joule_oauth.SIGNING_SECRET_ENV, "too-short")
    async with _http() as http:
        assert (await http.get(joule_oauth.AS_METADATA_PATH)).status_code == 404


async def test_signing_secret_replaces_the_binding_secret(uaa, monkeypatch):
    async with _http() as http:
        cid = await _client_id(http)
        monkeypatch.setenv(joule_oauth.SIGNING_SECRET_ENV, "x" * 32)
        assert (await _authorize(http, cid)).status_code == 400
        cid2 = await _client_id(http)
        assert cid2 != cid
        monkeypatch.setattr(auth, "get_xsuaa_credentials",
                            lambda: {**CREDS, "clientsecret": "rotated"})
        assert (await _authorize(http, cid2)).status_code == 200


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------
async def test_register_exact_uri(uaa):
    async with _http() as http:
        r = await _register(http)
    assert r.status_code == 201
    body = r.json()
    assert body["redirect_uris"] == [CLIENT_REDIRECT]
    assert body["token_endpoint_auth_method"] == "none"
    assert body["grant_types"] == ["authorization_code", "refresh_token"]
    assert body["response_types"] == ["code"]
    assert body["client_id"].startswith("jmc.")
    assert body["client_id_issued_at"] > 0
    assert body["client_id_expires_at"] == body["client_id_issued_at"] + 2592000
    assert len(body["client_id"]) <= joule_oauth.MAX_CLIENT_ID


async def test_client_id_without_expiry(uaa, monkeypatch):
    monkeypatch.setenv(joule_oauth.DCR_TTL_ENV, "0")
    async with _http() as http:
        r = await _register(http)
    assert r.json()["client_id_expires_at"] == 0


async def test_client_id_expires(uaa, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(joule_oauth, "_now", lambda: clock[0])
    monkeypatch.setenv(joule_oauth.DCR_TTL_ENV, "100")
    async with _http() as http:
        cid = await _client_id(http)
        assert (await _authorize(http, cid)).status_code == 200
        clock[0] += 101
        assert (await _authorize(http, cid)).status_code == 400


async def test_registration_refused_by_default(uaa, monkeypatch, caplog):
    monkeypatch.delenv(joule_oauth.REDIRECT_ENV)
    caplog.set_level(logging.WARNING, logger="agents.joule_oauth")
    async with _http() as http:
        r = await _register(http, ["https://client.example.test:8443/secret/path?q=hidden"])
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"
    assert "secret" not in r.text and "client.example" not in r.text
    warnings = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "https://client.example.test:8443" in warnings[0]
    assert "secret" not in warnings[0] and "hidden" not in warnings[0]


@pytest.mark.parametrize("uri,ok", [
    ("https://other.example.test/cb/x", True),
    ("https://other.example.test/cb/", True),
    ("https://other.example.test/cbx", False),
    ("https://other.example.test.evil.test/cb/x", False),
    ("https://other.example.test:444/cb/x", False),
    ("http://other.example.test/cb/x", False),
    ("https://other.example.test/cb/../evil", False),
    ("https://other.example.test/cb/%2e%2e/evil", False),
    ("http://localhost:33418/callback", True),
    ("http://localhost/callback", True),
    ("http://127.0.0.1:5000/callback", False),
    ("https://localhost:33418/callback", False),
    ("https://user:pw@client.example.test/oauth/callback", False),
    ("https://client.example.test/oauth/callback#frag", False),
    ("https://client.example.test/oauth/callback/", False),
    ("ftp://client.example.test/oauth/callback", False),
    ("cursor://anysphere.cursor-mcp/oauth/callback", True),
    ("cursor://anysphere.cursor-mcp/other", False),
    ("vscode://ms.vscode/whatever?x=1", True),
    ("vscode://user@ms.vscode/whatever", False),
    ("vscode://ms.vscode/whatever#f", False),
    ("javascript:alert(1)", False),
])
async def test_allow_list_rules(uaa, monkeypatch, uri, ok):
    monkeypatch.setenv(joule_oauth.REDIRECT_ENV, ", ".join([
        CLIENT_REDIRECT, "https://other.example.test/cb/*", "http://localhost:*",
        "cursor://anysphere.cursor-mcp/oauth/callback", "vscode:*", "javascript:*"]))
    async with _http() as http:
        r = await _register(http, [uri])
    assert (r.status_code == 201) is ok, (uri, r.text)


async def test_loopback_ip_entry(uaa, monkeypatch):
    monkeypatch.setenv(joule_oauth.REDIRECT_ENV, "http://127.0.0.1:*")
    async with _http() as http:
        assert (await _register(http, ["http://127.0.0.1:5000/cb"])).status_code == 201
        assert (await _register(http, ["http://localhost:5000/cb"])).status_code == 400


async def test_one_bad_uri_refuses_the_registration(uaa):
    async with _http() as http:
        r = await _register(http, [CLIENT_REDIRECT, "https://evil.example.test/cb"])
    assert r.status_code == 400


@pytest.mark.parametrize("body", [
    {}, {"redirect_uris": []}, {"redirect_uris": "x"}, {"redirect_uris": [1]},
    {"redirect_uris": [CLIENT_REDIRECT] * 6}, [CLIENT_REDIRECT],
    {"redirect_uris": [CLIENT_REDIRECT], "client_name": 5},
])
async def test_register_bad_body(uaa, body):
    async with _http() as http:
        r = await http.post(joule_oauth.REGISTER_PATH, json=body)
    assert r.status_code == 400
    assert r.json()["error"] in ("invalid_client_metadata", "invalid_redirect_uri")


async def test_register_body_cap(uaa):
    async with _http() as http:
        r = await http.post(joule_oauth.REGISTER_PATH,
                            content=b'{"redirect_uris": ["' + b"a" * 20000 + b'"]}',
                            headers={"content-type": "application/json"})
    assert r.status_code in (400, 413)


# ---------------------------------------------------------------------------
# Client ids
# ---------------------------------------------------------------------------
async def test_tampered_client_id_is_refused(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        prefix, payload, mac = cid.split(".")
        other = base64.urlsafe_b64encode(json.dumps(
            {"r": ["https://evil.example.test/cb"], "iat": 1}).encode()).rstrip(b"=").decode()
        for bad in (f"{prefix}.{other}.{mac}", cid[:-2] + "AA", "jmc.x.y", "x" * 5000, ""):
            r = await _authorize(http, bad)
            assert r.status_code == 400, bad
            assert "location" not in r.headers
            assert "evil" not in r.text


async def test_client_id_signed_with_another_secret_is_refused(uaa, monkeypatch):
    async with _http() as http:
        cid = await _client_id(http)
        monkeypatch.setattr(auth, "get_xsuaa_credentials",
                            lambda: {**CREDS, "clientsecret": "rotated"})
        assert (await _authorize(http, cid)).status_code == 400


async def test_allow_list_checked_again_at_authorize(uaa, monkeypatch):
    async with _http() as http:
        cid = await _client_id(http)
        monkeypatch.setenv(joule_oauth.REDIRECT_ENV, "https://other.example.test/cb/*")
        r = await _authorize(http, cid)
    assert r.status_code == 400
    assert "location" not in r.headers


# ---------------------------------------------------------------------------
# Authorize: the approval page
# ---------------------------------------------------------------------------
async def test_approval_page(uaa):
    async with _http() as http:
        r = await http.post(joule_oauth.REGISTER_PATH, json={
            "redirect_uris": [CLIENT_REDIRECT],
            "client_name": "<b>Joule</b>‮\x07" + "n" * 200})
        cid = r.json()["client_id"]
        page = await _authorize(http, cid)
    assert page.status_code == 200
    h = page.headers
    assert h["content-type"].startswith("text/html")
    assert h["cache-control"] == "no-store"
    assert h["referrer-policy"] == "origin"
    csp = h["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "style-src 'unsafe-inline'" in csp
    text = page.text
    assert "<script" not in text.lower() and "src=" not in text.lower()
    assert "&lt;b&gt;Joule&lt;/b&gt;" in text and "<b>Joule" not in text
    assert "‮" not in text and "\x07" not in text
    assert "n" * 101 not in text
    assert "unverified" in text.lower()
    assert BASE in text and html.escape(CLIENT_REDIRECT) in text
    assert "as you" in text
    assert 'value="approve"' in text and 'value="deny"' in text
    assert 'method="post"' in text
    cookie = h["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie.replace(
        "Lax", "lax")
    assert cookie.startswith("__Host-") and "Domain" not in cookie and "Path=/" in cookie
    assert not uaa.requests


async def test_approve_redirects_to_xsuaa_with_narrowed_scope(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        r = await _consent(http, cid, resource=BASE + "/mcp/agents")
    assert r.status_code == 303
    assert r.headers["cache-control"] == "no-store"
    loc = r.headers["location"]
    assert loc.startswith(UAA + "/oauth/authorize?")
    q = _q(loc)
    assert q["scope"] == [f"{XSAPP}.joule openid"]
    assert q["client_id"] == [CREDS["clientid"]]
    assert q["redirect_uri"] == [BASE + "/mcp/oauth/callback"]
    assert q["response_type"] == ["code"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"] == [CHALLENGE]
    state = q["state"][0]
    assert re.fullmatch(r"[A-Za-z0-9_.-]+", state) and "+" not in state
    assert set(q) == {"scope", "client_id", "redirect_uri", "response_type",
                      "code_challenge", "code_challenge_method", "state"}
    assert "__Host-" in r.headers["set-cookie"]


async def test_state_survives_a_plus_in_the_client_state(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        loc = await _to_xsuaa(http, cid, state="a+b/c==")
        state = _q(loc)["state"][0]
        assert "+" not in state
        cb = await http.get(joule_oauth.CALLBACK_PATH, params={"state": state, "code": "c"})
    assert _q(cb.headers["location"])["state"] == ["a+b/c=="]


async def test_deny_redirects_access_denied(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        r = await _consent(http, cid, action="deny")
    assert r.status_code == 303
    q = _q(r.headers["location"])
    assert r.headers["location"].startswith(CLIENT_REDIRECT + "?")
    assert q["error"] == ["access_denied"] and q["state"] == ["client-st"]
    assert q["iss"] == [BASE]
    assert not uaa.requests


async def test_approve_needs_the_same_origin(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        r = await _consent(http, cid, origin="https://evil.example.test")
        assert r.status_code == 403 and "location" not in r.headers
        page = await _authorize(http, cid)
        form = _fields(page.text) | {"consent_action": "approve"}
        r = await http.post(joule_oauth.AUTHORIZE_PATH, data=form)  # no Origin
    assert r.status_code == 403


async def test_approve_needs_the_consent_cookie(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        page = await _authorize(http, cid)
        form = _fields(page.text) | {"consent_action": "approve"}
    async with _http() as other_browser:
        r = await other_browser.post(joule_oauth.AUTHORIZE_PATH, data=form,
                                     headers={"Origin": BASE})
    assert r.status_code == 403


@pytest.mark.parametrize("field,value", [
    ("redirect_uri", "https://other.example.test/cb/x"),
    ("code_challenge", "c" * 43),
    ("state", "changed"),
    ("consent_proof", "1.AAAA"),
    ("consent_action", "maybe"),
])
async def test_approve_is_bound_to_the_exact_request(uaa, field, value):
    async with _http() as http:
        cid = await _client_id(http, [CLIENT_REDIRECT, "https://other.example.test/cb/x"])
        page = await _authorize(http, cid)
        form = _fields(page.text) | {"consent_action": "approve", field: value}
        r = await http.post(joule_oauth.AUTHORIZE_PATH, data=form, headers={"Origin": BASE})
    assert r.status_code in (400, 403)
    assert "location" not in r.headers
    assert not uaa.requests


async def test_approve_expires(uaa, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(joule_oauth, "_now", lambda: clock[0])
    async with _http() as http:
        cid = await _client_id(http)
        page = await _authorize(http, cid)
        form = _fields(page.text) | {"consent_action": "approve"}
        clock[0] += joule_oauth.FLOW_TTL + 1
        r = await http.post(joule_oauth.AUTHORIZE_PATH, data=form, headers={"Origin": BASE})
    assert r.status_code == 403


async def test_authorize_unknown_redirect_uri_is_a_page(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        r = await _authorize(http, cid, redirect_uri="https://other.example.test/cb/x")
    assert r.status_code == 400
    assert "location" not in r.headers
    assert r.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("over,error", [
    ({"response_type": "token"}, "unsupported_response_type"),
    ({"code_challenge_method": "plain"}, "invalid_request"),
    ({"code_challenge_method": None}, "invalid_request"),
    ({"code_challenge": None}, "invalid_request"),
    ({"code_challenge": "short"}, "invalid_request"),
    ({"code_challenge": "a" * 42 + "!"}, "invalid_request"),
    ({"resource": "https://elsewhere.example.test/mcp"}, "invalid_target"),
])
async def test_authorize_errors_redirect_to_the_client(uaa, over, error):
    async with _http() as http:
        cid = await _client_id(http)
        r = await _authorize(http, cid, **over)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith(CLIENT_REDIRECT + "?")
    q = _q(loc)
    assert q["error"] == [error]
    assert q["state"] == ["client-st"]
    assert q["iss"] == [BASE]
    assert "elsewhere" not in loc and "short" not in loc


async def test_authorize_state_too_long(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        r = await _authorize(http, cid, state="s" * 513)
    assert r.status_code == 302
    q = _q(r.headers["location"])
    assert q["error"] == ["invalid_request"]
    assert "state" not in q


async def test_authorize_without_state(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid, state=None))["state"][0]
        cb = await http.get(joule_oauth.CALLBACK_PATH, params={"state": state, "code": "c"})
    assert "state" not in _q(cb.headers["location"])
    assert "code" in _q(cb.headers["location"])


async def test_authorize_keeps_the_clients_query(uaa, monkeypatch):
    uri = "https://other.example.test/cb/x?tenant=a"
    monkeypatch.setenv(joule_oauth.REDIRECT_ENV, uri)
    async with _http() as http:
        cid = await _client_id(http, [uri])
        r = await _authorize(http, cid, redirect_uri=uri, response_type="token")
    q = _q(r.headers["location"])
    assert q["tenant"] == ["a"] and q["error"] == ["unsupported_response_type"]


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------
async def test_callback_wraps_the_code_and_fetches_nothing(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
    assert not uaa.requests
    assert code.startswith("jmcode.")
    assert re.fullmatch(r"[A-Za-z0-9_.-]+", code)


async def test_callback_needs_the_browser_that_approved(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
    async with _http() as other_browser:
        r = await other_browser.get(joule_oauth.CALLBACK_PATH,
                                    params={"state": state, "code": "c"})
    assert r.status_code == 400 and "location" not in r.headers


async def test_callback_cookie_is_single_use(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
        first = await http.get(joule_oauth.CALLBACK_PATH, params={"state": state, "code": "c"})
        again = await http.get(joule_oauth.CALLBACK_PATH, params={"state": state, "code": "c"})
    assert first.status_code == 302
    assert again.status_code == 400


@pytest.mark.parametrize("bad", ["nope", "", "a.b", "a+b.c"])
async def test_callback_bad_state(uaa, bad):
    async with _http() as http:
        r = await http.get(joule_oauth.CALLBACK_PATH, params={"state": bad, "code": "c"})
    assert r.status_code == 400 and "location" not in r.headers
    assert "nope" not in r.text


async def test_callback_tampered_state(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
        payload, mac = state.split(".")
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        data["r"] = "https://evil.example.test/cb"
        forged = base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()
        r = await http.get(joule_oauth.CALLBACK_PATH,
                           params={"state": f"{forged}.{mac}", "code": "c"})
    assert r.status_code == 400 and "location" not in r.headers


async def test_callback_expired_state(uaa, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(joule_oauth, "_now", lambda: clock[0])
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
        clock[0] += joule_oauth.FLOW_TTL + 1
        r = await http.get(joule_oauth.CALLBACK_PATH, params={"state": state, "code": "c"})
    assert r.status_code == 400


async def test_callback_rechecks_the_allow_list(uaa, monkeypatch):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
        monkeypatch.setenv(joule_oauth.REDIRECT_ENV, "")
        r = await http.get(joule_oauth.CALLBACK_PATH, params={"state": state, "code": "c"})
    assert r.status_code == 400 and "location" not in r.headers


async def test_callback_xsuaa_error_is_access_denied(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
        r = await http.get(joule_oauth.CALLBACK_PATH,
                           params={"state": state, "error": "invalid_scope",
                                   "error_description": "secret detail"})
    q = _q(r.headers["location"])
    assert q["error"] == ["access_denied"]
    assert q["state"] == ["client-st"] and q["iss"] == [BASE]
    assert "secret" not in r.headers["location"] and "invalid_scope" not in r.headers["location"]


# ---------------------------------------------------------------------------
# Token endpoint
# ---------------------------------------------------------------------------
def _code_form(code_: str, cid: str, **over) -> dict[str, str]:
    form = {"grant_type": "authorization_code", "code": code_, "client_id": cid,
            "redirect_uri": CLIENT_REDIRECT, "code_verifier": VERIFIER}
    form.update(over)
    return {k: v for k, v in form.items() if v is not None}


async def test_token_happy_path(uaa, caplog):
    caplog.set_level(logging.DEBUG)
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    rt = body.pop("refresh_token")
    assert body == {"access_token": "at-user", "token_type": "Bearer", "expires_in": 3600,
                    "scope": f"{XSAPP}.joule openid"}
    assert rt.startswith("jmrt.") and "rt-1" not in rt
    sent = uaa.requests[-1]
    assert str(sent.url) == UAA + "/oauth/token"
    form = parse_qs(sent.content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["uaa-code"]
    assert form["redirect_uri"] == [BASE + "/mcp/oauth/callback"]
    assert form["code_verifier"] == [VERIFIER]
    basic = base64.b64encode(f"{CREDS['clientid']}:{CREDS['clientsecret']}".encode()).decode()
    assert sent.headers["authorization"] == "Basic " + basic
    for secret in ("at-user", "rt-1", rt, code, cid, VERIFIER, "uaa-code"):
        assert secret not in caplog.text


async def test_token_without_refresh_token(uaa):
    uaa.answer = (200, {"access_token": "at-user", "expires_in": 10})
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 200
    assert "refresh_token" not in r.json()


@pytest.mark.parametrize("over,error,status", [
    ({"redirect_uri": "https://other.example.test/cb/x"}, "invalid_grant", 400),
    ({"redirect_uri": None}, "invalid_grant", 400),
    ({"client_id": "jmc.bad.mac"}, "invalid_client", 401),
    ({"client_id": None}, "invalid_client", 401),
    ({"code": "jmcode.forged.mac"}, "invalid_grant", 400),
    ({"code": "raw-xsuaa-code"}, "invalid_grant", 400),
    ({"code_verifier": None}, "invalid_request", 400),
    ({"code_verifier": "short"}, "invalid_request", 400),
])
async def test_token_refusals_never_reach_xsuaa(uaa, over, error, status):
    async with _http() as http:
        cid = await _client_id(http, [CLIENT_REDIRECT, "https://other.example.test/cb/x"])
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, cid, **over))
    assert r.status_code == status, r.text
    assert r.json()["error"] == error
    assert r.headers["cache-control"] == "no-store"
    for v in over.values():
        if v:
            assert v not in r.text
    assert not uaa.requests


async def test_token_xsuaa_refuses_the_verifier(uaa, caplog):
    uaa.answer = (400, {"error": "invalid_grant", "error_description": "leaky detail"})
    caplog.set_level(logging.INFO)
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, cid, code_verifier="w" * 50))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert "leaky" not in r.text and "leaky" not in caplog.text


async def test_token_code_of_another_client(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        other = await _client_id(http, [CLIENT_REDIRECT, "https://other.example.test/cb/x"])
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, other))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert not uaa.requests


async def test_token_code_expires(uaa, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(joule_oauth, "_now", lambda: clock[0])
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        clock[0] += joule_oauth.CODE_TTL + 1
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("token,description", [
    ("at-no-joule", "The user lacks the Agent Joule User role"),
    ("at-technical", None),
    ("not-a-valid-token", None),
])
async def test_token_checks_the_access_token(uaa, token, description):
    uaa.answer = (200, {"access_token": token, "refresh_token": "rt-x", "expires_in": 60})
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 400
    body = r.json()
    assert body["error"] == "invalid_grant"
    assert token not in r.text and "rt-x" not in r.text
    if description:
        assert body["error_description"] == description


async def test_token_grant_type_errors(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        r1 = await _token(http, grant_type="client_credentials", client_id=cid)
        r2 = await _token(http, client_id=cid)
        r3 = await http.post(joule_oauth.TOKEN_PATH, json={"grant_type": "authorization_code"})
        r4 = await http.post(joule_oauth.TOKEN_PATH,
                             content="grant_type=refresh_token&grant_type=refresh_token",
                             headers={"content-type": "application/x-www-form-urlencoded"})
    assert r1.status_code == 400 and r1.json()["error"] == "unsupported_grant_type"
    assert "client_credentials" not in r1.text
    assert r2.json()["error"] == "invalid_request"
    assert r3.json()["error"] == "invalid_request"
    assert r4.json()["error"] == "invalid_request"


async def _refresh_token(http, cid: str) -> str:
    code = await _through_callback(http, cid)
    r = await _token(http, **_code_form(code, cid))
    return r.json()["refresh_token"]


async def test_refresh_token(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        rt = await _refresh_token(http, cid)
        uaa.answer = (200, {"access_token": "at-user-2", "refresh_token": "rt-2",
                            "expires_in": 900})
        r = await _token(http, grant_type="refresh_token", refresh_token=rt, client_id=cid)
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        body = r.json()
        rt2 = body.pop("refresh_token")
        assert body == {"access_token": "at-user-2", "token_type": "Bearer", "expires_in": 900,
                        "scope": f"{XSAPP}.joule openid"}
        form = parse_qs(uaa.requests[-1].content.decode())
        assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["rt-1"]
        assert uaa.requests[-1].headers["authorization"].startswith("Basic ")
        # Rotation keeps the binding to the client.
        uaa.answer = (200, {"access_token": "at-user", "expires_in": 900})
        r = await _token(http, grant_type="refresh_token", refresh_token=rt2, client_id=cid)
        assert r.status_code == 200
        assert parse_qs(uaa.requests[-1].content.decode())["refresh_token"] == ["rt-2"]


async def test_refresh_is_bound_to_the_client(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        other = await _client_id(http, [CLIENT_REDIRECT, "https://other.example.test/cb/x"])
        rt = await _refresh_token(http, cid)
        n = len(uaa.requests)
        foreign = await _token(http, grant_type="refresh_token", refresh_token=rt,
                               client_id=other)
        raw = await _token(http, grant_type="refresh_token", refresh_token="rt-1",
                           client_id=cid)
    for r in (foreign, raw):
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert len(uaa.requests) == n


async def test_refresh_needs_a_valid_client(uaa, monkeypatch):
    async with _http() as http:
        cid = await _client_id(http)
        rt = await _refresh_token(http, cid)
        n = len(uaa.requests)
        bad = await _token(http, grant_type="refresh_token", refresh_token=rt,
                           client_id="jmc.a.b")
        monkeypatch.setenv(joule_oauth.REDIRECT_ENV, "")
        removed = await _token(http, grant_type="refresh_token", refresh_token=rt,
                               client_id=cid)
    assert bad.status_code == 401 and bad.json()["error"] == "invalid_client"
    assert removed.status_code == 401
    assert len(uaa.requests) == n


@pytest.mark.parametrize("answer", [
    (400, {"error": "invalid_token"}),
    (200, {"access_token": "at-no-joule", "expires_in": 5}),
    (200, {"access_token": "at-technical"}),
    (200, {"no": "token"}),
])
async def test_refresh_refusals(uaa, answer):
    async with _http() as http:
        cid = await _client_id(http)
        rt = await _refresh_token(http, cid)
        uaa.answer = answer
        r = await _token(http, grant_type="refresh_token", refresh_token=rt, client_id=cid)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert "at-" not in r.text


async def test_refresh_without_refresh_token(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        r = await _token(http, grant_type="refresh_token", client_id=cid)
    assert r.json()["error"] == "invalid_request"


# ---------------------------------------------------------------------------
# The real app
# ---------------------------------------------------------------------------
async def test_real_app_serves_the_facade_anonymously_on_cf(uaa, monkeypatch):
    monkeypatch.setattr(app_module, "ON_CF", True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_module.app),
                                 base_url=BASE) as http:
        assert (await http.get(joule_oauth.AS_METADATA_PATH)).status_code == 200
        cid = await _client_id(http)
        assert (await _authorize(http, cid)).status_code == 200
        r = await _consent(http, cid)
        assert r.status_code == 303
        r = await _token(http, grant_type="refresh_token", client_id="jmc.a.b",
                         refresh_token="x")
        assert r.status_code == 401 and r.json()["error"] == "invalid_client"


# ---------------------------------------------------------------------------
# Review fix round 1
# ---------------------------------------------------------------------------
TOKENS["at-admin"] = {**USER_CLAIMS, "scope": [f"{XSAPP}.joule", f"{XSAPP}.admin", "openid"]}
TOKENS["at-foreign-app"] = {**USER_CLAIMS,
                            "scope": [f"{XSAPP}.joule", "openid", "otherapp!t2.admin"]}


async def test_code_grant_refuses_a_widened_token(uaa, caplog):
    uaa.answer = (200, {"access_token": "at-admin", "refresh_token": "rt-x", "expires_in": 60})
    caplog.set_level(logging.INFO, logger="agents.joule_oauth")
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert "at-admin" not in r.text and "rt-x" not in r.text
    warnings = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "admin" not in warnings[0] and XSAPP not in warnings[0]


async def test_refresh_grant_refuses_a_widened_token(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        rt = await _refresh_token(http, cid)
        uaa.answer = (200, {"access_token": "at-admin", "refresh_token": "rt-2"})
        r = await _token(http, grant_type="refresh_token", refresh_token=rt, client_id=cid)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert "at-admin" not in r.text


async def test_scopes_of_another_app_do_not_widen(uaa):
    uaa.answer = (200, {"access_token": "at-foreign-app", "expires_in": 60})
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 200


@pytest.mark.parametrize("body", [b"[" * 16000, b'{"a":' * 3000 + b"1" + b"}" * 3000],
                         ids=["lists", "objects"])
async def test_deeply_nested_registration_body(uaa, body):
    async with _http() as http:
        r = await http.post(joule_oauth.REGISTER_PATH, content=body,
                            headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_client_metadata"


async def test_deeply_nested_xsuaa_answer(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        joule_oauth._transport = httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"[" * 60000))
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def _forge(label: str, payload: dict[str, Any], prefix: str = "") -> str:
    fac = joule_oauth.facade()
    assert fac is not None
    return joule_oauth.seal(fac.key(label), payload, prefix)


@pytest.mark.parametrize("kind", ["state", "client_id", "code_under_state_key",
                                  "code_under_client_key"])
async def test_envelopes_do_not_cross_purposes_as_code(uaa, kind):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
        shaped = {"x": "uaa-code", "c": joule_oauth.digest(cid),
                  "r": joule_oauth.digest(CLIENT_REDIRECT), "exp": int(joule_oauth._now()) + 60}
        code = {
            "state": state,
            "client_id": cid,
            "code_under_state_key": _forge("joule-mcp/state/v1", shaped, "jmcode."),
            "code_under_client_key": _forge("joule-mcp/dcr-client/v1", shaped, "jmcode."),
        }[kind]
        r = await _token(http, **_code_form(code, cid))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert not uaa.requests


async def test_code_envelope_is_no_refresh_token(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        code = await _through_callback(http, cid)
        for rt in (code, "jmrt." + code[len("jmcode."):],
                   _forge("joule-mcp/code/v1", {"t": "rt-1", "c": joule_oauth.digest(cid)},
                          "jmrt.")):
            r = await _token(http, grant_type="refresh_token", refresh_token=rt, client_id=cid)
            assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert not uaa.requests


async def test_state_signed_under_the_code_key_is_refused(uaa):
    async with _http() as http:
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
        payload = json.loads(base64.urlsafe_b64decode(
            state.split(".")[0] + "=" * (-len(state.split(".")[0]) % 4)))
        forged = _forge("joule-mcp/code/v1", payload)
        r = await http.get(joule_oauth.CALLBACK_PATH, params={"state": forged, "code": "c"})
    assert r.status_code == 400 and "location" not in r.headers


@pytest.mark.parametrize("uri,ok", [
    ("https://OTHER.example.test/cb/x", True),          # a host is case-insensitive
    ("https://other.example.test:443/cb/x", False),     # an entry without a port: no port
    ("https://other.example.test./cb/x", False),        # trailing-dot host
    ("https://other.example.test//evil.example.test/x", False),
    ("https://other.example.test/cb/%2F../evil", False),
    ("https://other.example.test/cb/%2f..%2fevil", False),
    ("https://other.example.test/cb/%5C../evil", False),
])
async def test_allow_list_redirect_tricks(uaa, uri, ok):
    async with _http() as http:
        r = await _register(http, [uri])
    assert (r.status_code == 201) is ok, (uri, r.text)


async def test_exact_entry_is_case_sensitive(uaa):
    async with _http() as http:
        r = await _register(http, ["https://CLIENT.example.test/oauth/callback"])
    assert r.status_code == 400


async def test_prefix_entry_without_trailing_slash_is_a_string_prefix(uaa, monkeypatch):
    """Documented: a prefix entry should end in ``/``; without it ``/cb*``
    admits ``/cbevil`` on the same host."""
    monkeypatch.setenv(joule_oauth.REDIRECT_ENV, "https://a.example.test/cb*")
    async with _http() as http:
        assert (await _register(http, ["https://a.example.test/cbevil"])).status_code == 201
        assert (await _register(http, ["https://b.example.test/cb"])).status_code == 400


async def test_public_base_with_default_port(uaa, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://agents.example.test:443")
    fac = joule_oauth.facade()
    assert fac is not None and fac.origin == BASE
    async with _http() as http:
        cid = await _client_id(http)
        r = await _consent(http, cid, origin=BASE)
    assert r.status_code == 303


async def test_bad_callback_logs_info_not_warning(uaa, caplog):
    caplog.set_level(logging.INFO, logger="agents.joule_oauth")
    async with _http() as http:
        await http.get(joule_oauth.CALLBACK_PATH, params={"state": "x.y", "code": "c"})
        cid = await _client_id(http)
        state = _q(await _to_xsuaa(http, cid))["state"][0]
    async with _http() as other:
        await other.get(joule_oauth.CALLBACK_PATH, params={"state": state, "code": "c"})
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len([r for r in caplog.records if r.levelno == logging.INFO]) >= 2
