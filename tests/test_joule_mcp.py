"""The MCP server for Joule Work at ``/mcp/agents`` (``agents/joule_mcp.py``).

Driven with the ``mcp`` client in process over ``httpx.ASGITransport``, behind
the app's own ``JWTBindingMiddleware``:

* auth: no token is a 401 whose ``WWW-Authenticate`` names the RFC 9728
  protected-resource metadata; that document is served anonymously; a token
  without the ``joule`` scope and a client-credentials token are 403
  (``require_joule_user``'s rule); none of the answers echoes the token;
* ``tools/list``: ``list_agents`` plus one ``ask_<slug>`` per agent of
  ``registry.build.joule_agents`` the caller's tier allows, read per request;
* ``list_agents`` answers ``[{name, slug, description}]`` of the same set;
* ``ask_<slug>`` of an agent the build has no specialist for is the fixed
  "unknown tool" (the runs: ``tests/test_joule_mcp_ask.py``).

Run:  pytest tests/test_joule_mcp.py
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

import app as app_module  # noqa: E402
from agents import auth, joule_mcp  # noqa: E402
from agents.registry import registry  # noqa: E402

BASE = "https://agents.example.test"
UAA = "https://tenant.authentication.example.test"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp/agents"
SECRET = "tok-secret-value-123"


class _StubValidator:
    """Bearer token -> claims; scopes are plain names."""

    uaa_url = UAA

    def __init__(self, tokens: dict[str, dict[str, Any]]):
        self.tokens = tokens

    def validate(self, token: str) -> dict[str, Any]:
        if token not in self.tokens:
            raise HTTPException(status_code=401, detail="Invalid token")
        return self.tokens[token]

    def has_scope(self, payload: dict[str, Any], scope: str) -> bool:
        return scope in (payload.get("scope") or [])


TOKENS = {
    "basic": {"user_name": "jane", "user_uuid": "u-1", "grant_type": "authorization_code",
              "scope": ["user", "joule"]},
    "dev": {"user_name": "dan", "user_uuid": "u-2", "grant_type": "authorization_code",
            "scope": ["user", "joule", "developer"]},
    "no-scope": {"user_name": "nina", "user_uuid": "u-3", "scope": ["user"]},
    "technical": {"grant_type": "client_credentials", "client_id": "sb-x",
                  "sub": "sb-x", "scope": ["joule"]},
    SECRET: {"user_name": "sam", "user_uuid": "u-4", "scope": ["user"]},
}


def _build(joule: dict[str, str], configs: list[dict[str, Any]]) -> SimpleNamespace:
    return SimpleNamespace(joule_agents=dict(joule), configs=list(configs))


CONFIGS = [
    {"name": "Alpha", "description": "Answers\nalpha questions.", "tier": "basic"},
    {"name": "Beta", "description": "Beta things", "tier": "advanced"},
    {"name": "Gamma", "description": "g" * 1500, "tier": "basic"},
]
JOULE = {"alpha-one": "Alpha", "beta": "Beta", "gamma": "Gamma"}


@pytest.fixture
def validator(monkeypatch):
    v = _StubValidator(TOKENS)
    monkeypatch.setattr(auth, "_validator", v)
    monkeypatch.setattr(auth, "_validator_checked", True)
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    return v


@pytest.fixture
def build(monkeypatch):
    b = _build(JOULE, CONFIGS)
    monkeypatch.setattr(registry, "_build", b)
    return b


def _test_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(app_module.JWTBindingMiddleware)
    joule_mcp.install(app)
    return app


def _http(token: str | None = None) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_test_app()), base_url=BASE, headers=headers
    )


async def _session_call(token: str, fn):
    async with joule_mcp.running():
        async with _http(token) as http:
            async with streamable_http_client(
                f"{BASE}/mcp/agents/", http_client=http, terminate_on_close=False
            ) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await fn(session)


async def _tool_names(token: str) -> list[str]:
    async def fn(session):
        return [t.name for t in (await session.list_tools()).tools]

    return await _session_call(token, fn)


_INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "t", "version": "0"}},
}
_MCP_HEADERS = {"Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}


async def _raw_post(token: str | None) -> httpx.Response:
    async with joule_mcp.running():
        async with _http(token) as http:
            return await http.post("/mcp/agents/", json=_INIT, headers=_MCP_HEADERS)


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
EXPECTED_CHALLENGE = (
    f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp/agents"'
)


async def test_no_token_is_401_with_resource_metadata(validator, build):
    r = await _raw_post(None)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == EXPECTED_CHALLENGE


async def test_no_token_on_cf_reaches_the_challenge(validator, build, monkeypatch):
    # On CF the middleware refuses a token-less request itself; for the MCP
    # path it must leave the answer to the server so the challenge is sent.
    monkeypatch.setattr(app_module, "ON_CF", True)
    r = await _raw_post(None)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == EXPECTED_CHALLENGE


async def test_invalid_token_is_401_with_challenge_and_no_echo(validator, build, caplog):
    caplog.set_level(logging.DEBUG)
    r = await _raw_post("not-a-known-token-xyz")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == EXPECTED_CHALLENGE
    assert "not-a-known-token-xyz" not in r.text
    assert "not-a-known-token-xyz" not in caplog.text


async def test_protected_resource_metadata(validator):
    # Anonymous, as RFC 9728 has it: the client reads it before signing in.
    async with _http() as http:
        r = await http.get(METADATA_PATH)
    assert r.status_code == 200
    assert r.json() == {
        "resource": f"{BASE}/mcp/agents",
        "authorization_servers": [UAA],
        "bearer_methods_supported": ["header"],
    }


async def test_protected_resource_metadata_without_auth_server_is_404(monkeypatch):
    monkeypatch.setattr(auth, "_validator", None)
    monkeypatch.setattr(auth, "_validator_checked", True)
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    async with _http() as http:
        r = await http.get(METADATA_PATH)
    assert r.status_code == 404


async def test_without_joule_scope_is_403(validator, build, caplog):
    caplog.set_level(logging.DEBUG)
    r = await _raw_post(SECRET)
    assert r.status_code == 403
    assert SECRET not in r.text
    assert SECRET not in caplog.text


async def test_client_credentials_token_is_403(validator, build):
    r = await _raw_post("technical")
    assert r.status_code == 403
    assert r.json() == {"detail": "A signed-in user is required"}


async def test_not_running_is_503(validator, build):
    async with _http("basic") as http:
        r = await http.post("/mcp/agents/", json=_INIT, headers=_MCP_HEADERS)
    assert r.status_code == 503


# --------------------------------------------------------------------------
# tools/list and list_agents
# --------------------------------------------------------------------------
async def test_tools_for_a_basic_caller(validator, build):
    names = await _tool_names("basic")
    assert names == ["list_agents", "ask_alpha_one", "ask_gamma"]


async def test_tools_for_an_advanced_caller(validator, build):
    names = await _tool_names("dev")
    assert names == ["list_agents", "ask_alpha_one", "ask_beta", "ask_gamma"]


async def test_tool_descriptions_and_schema(validator, build):
    async def fn(session):
        return {t.name: t for t in (await session.list_tools()).tools}

    tools = await _session_call("basic", fn)
    assert tools["ask_alpha_one"].description == "Answers alpha questions."
    assert tools["ask_gamma"].description == "g" * 1000
    schema = tools["ask_alpha_one"].inputSchema
    assert schema["required"] == ["question"]
    assert set(schema["properties"]) == {"question", "conversation_id"}


async def test_list_agents(validator, build):
    async def fn(session):
        return await session.call_tool("list_agents", {})

    result = await _session_call("basic", fn)
    assert not result.isError
    assert json.loads(result.content[0].text) == [
        {"name": "Alpha", "slug": "alpha-one", "description": "Answers alpha questions."},
        {"name": "Gamma", "slug": "gamma", "description": "g" * 1000},
    ]


async def test_reload_switches_an_agent_off(validator, build, monkeypatch):
    assert "ask_gamma" in await _tool_names("basic")
    monkeypatch.setattr(registry, "_build", _build({"alpha-one": "Alpha"}, CONFIGS))
    assert await _tool_names("basic") == ["list_agents", "ask_alpha_one"]


async def test_slug_clash_leaves_both_out(validator, monkeypatch, caplog):
    configs = [{"name": "A", "description": "a", "tier": "basic"},
               {"name": "B", "description": "b", "tier": "basic"},
               {"name": "C", "description": "c", "tier": "basic"}]
    monkeypatch.setattr(registry, "_build", _build(
        {"x-y": "A", "x_y": "B", "c": "C"}, configs))
    caplog.set_level(logging.WARNING)
    assert await _tool_names("basic") == ["list_agents", "ask_c"]
    assert sum("ask_x_y" in r.getMessage() for r in caplog.records) == 1


async def test_long_slug_left_out(validator, monkeypatch):
    long_slug = "a" * 61
    monkeypatch.setattr(registry, "_build", _build(
        {long_slug: "A", "a" * 60: "B"},
        [{"name": "A", "description": "a"}, {"name": "B", "description": "b"}]))
    names = await _tool_names("basic")
    assert names == ["list_agents", "ask_" + "a" * 60]
    assert all(len(n) <= 64 for n in names)


async def test_no_registry_yet_lists_only_list_agents(validator, monkeypatch):
    monkeypatch.setattr(registry, "_build", None)
    assert await _tool_names("basic") == ["list_agents"]


# --------------------------------------------------------------------------
# tools/call refusals
# --------------------------------------------------------------------------
async def test_ask_without_a_built_specialist_is_unknown_tool(validator, build):
    async def fn(session):
        return await session.call_tool("ask_alpha_one", {"question": "hi"})

    result = await _session_call("basic", fn)
    assert result.isError
    assert result.content[0].text == joule_mcp.UNKNOWN_TOOL


async def test_hidden_or_unknown_tool_is_a_fixed_error(validator, build):
    async def fn(session):
        return [await session.call_tool(name, {"question": "q"})
                for name in ("ask_beta", "ask_<script>secret")]

    for result in await _session_call("basic", fn):
        assert result.isError
        assert result.content[0].text == joule_mcp.UNKNOWN_TOOL


# --------------------------------------------------------------------------
# Wiring in app.py
# --------------------------------------------------------------------------
async def test_real_app_routes_before_the_chat_catch_all(validator):
    # The real app (no lifespan run here): the chat app's "/" mount would
    # answer these paths if the MCP routes came after it.
    transport = httpx.ASGITransport(app=app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as http:
        meta = await http.get(METADATA_PATH)
        for path in ("/mcp/agents", "/mcp/agents/"):
            r = await http.post(path, json=_INIT, headers=_MCP_HEADERS)
            assert r.status_code == 401
            assert r.headers["www-authenticate"] == EXPECTED_CHALLENGE
    assert meta.status_code == 200
    assert meta.json()["resource"] == f"{BASE}/mcp/agents"


def test_lifespan_runs_the_session_manager():
    import inspect

    src = inspect.getsource(app_module.lifespan)
    assert "joule_mcp.running()" in src


def test_stateless_json_manager():
    manager = joule_mcp.new_session_manager()
    assert manager.stateless is True
    assert manager.json_response is True


# --------------------------------------------------------------------------
# The public base of the challenge and the metadata
# --------------------------------------------------------------------------
def _no_public_base(monkeypatch) -> None:
    for var in auth.PUBLIC_BASE_URL_VARS:
        monkeypatch.delenv(var, raising=False)


async def test_enforced_without_public_base_never_uses_a_header(validator, build,
                                                                monkeypatch):
    # Where tokens are enforced only the configured base is used: a
    # forwarded host is caller-controlled and must not name the resource.
    _no_public_base(monkeypatch)
    monkeypatch.setattr(auth, "auth_enforced", lambda: True)
    headers = {**_MCP_HEADERS, "X-Forwarded-Host": "evil.example", "Host": "evil.example"}
    async with joule_mcp.running():
        async with _http() as http:
            r = await http.post("/mcp/agents/", json=_INIT, headers=headers)
            meta = await http.get(METADATA_PATH, headers={"X-Forwarded-Host": "evil.example"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert meta.status_code == 404
    assert meta.json() == {"detail": "Not found"}
    assert "evil" not in meta.text


async def test_enforced_with_public_base_uses_it(validator, build, monkeypatch):
    monkeypatch.setattr(auth, "auth_enforced", lambda: True)
    async with joule_mcp.running():
        async with _http() as http:
            r = await http.post("/mcp/agents/", json=_INIT,
                                headers={**_MCP_HEADERS, "X-Forwarded-Host": "evil.example"})
    assert r.headers["www-authenticate"] == EXPECTED_CHALLENGE


@pytest.mark.parametrize("bad", [
    "https://exémple.test",          # not latin-1 safe / not ASCII
    "https://exāmple.test",          # not latin-1 at all
    "https://a.test\r\nX-Evil: 1",        # control characters
    "https://a.test\"x",                  # would break the quoted value
    "ftp://a.test",                       # not http(s)
    "javascript:alert(1)",
    "https://",                           # no host
    "https://user:pw@a.test",             # userinfo
    "https://a.test/?q=1",                # query
], ids=["latin1", "non-latin1", "crlf", "quote", "ftp", "js", "no-host", "userinfo",
        "query"])
async def test_bad_base_is_left_out_never_a_500(monkeypatch, bad):
    _no_public_base(monkeypatch)
    monkeypatch.setattr(auth, "auth_enforced", lambda: False)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    token = auth.current_base_url.set(bad)
    try:
        assert joule_mcp.challenge() == "Bearer"
        await joule_mcp.send_refusal(send, 401, "Authentication required")
    finally:
        auth.current_base_url.reset(token)
    headers = dict(sent[0]["headers"])
    assert sent[0]["status"] == 401
    assert headers[b"www-authenticate"] == b"Bearer"


async def test_bad_configured_base_is_left_out_too(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://exāmple.test")
    monkeypatch.setattr(auth, "auth_enforced", lambda: True)
    assert joule_mcp.challenge() == "Bearer"


async def test_local_fallback_to_a_valid_forwarded_base(monkeypatch):
    _no_public_base(monkeypatch)
    monkeypatch.setattr(auth, "auth_enforced", lambda: False)
    token = auth.current_base_url.set("http://localhost:7932")
    try:
        assert joule_mcp.challenge() == (
            'Bearer resource_metadata="http://localhost:7932'
            '/.well-known/oauth-protected-resource/mcp/agents"'
        )
    finally:
        auth.current_base_url.reset(token)
