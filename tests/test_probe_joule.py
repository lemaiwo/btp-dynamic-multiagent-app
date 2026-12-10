"""Tests for ``scripts/probe_joule.py``, the receiver that records what Joule sends.

The important properties: the A2A and MCP endpoints answer what a client
needs to go on, a push notification is sent only to an allow-listed host, and
what is printed is names, counts and fixed claims only: never a token, a
header value, the user's text, an e-mail or a user name.

No network: the server listens on 127.0.0.1, port 0; the webhook call is
patched.

Run:  python -m pytest tests/test_probe_joule.py
"""

from __future__ import annotations

import base64
import json
import re
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import probe_joule as probe  # noqa: E402
import pytest  # noqa: E402

EMAIL = "planted.person@example.test"
USER_NAME = "PLANTED-USER-NAME"
TEXT = "PLANTED-UTTERANCE what is my leave balance"
PUSH_TOKEN = "PLANTED-PUSH-TOKEN"


def _b64(data: dict) -> str:
    raw = json.dumps(data).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwt(payload: dict) -> str:
    return f"{_b64({'alg': 'none'})}.{_b64(payload)}."


USER_JWT = _jwt({
    "user_name": USER_NAME, "email": EMAIL, "grant_type": "authorization_code",
    "iss": "https://x.authentication.eu10.hana.ondemand.com/oauth/token",
    "scope": ["a.user", "openid"], "aud": ["a", "b", "c"], "azp": "cid-1", "cid": "cid-1"})
CC_JWT = _jwt({
    "grant_type": "client_credentials", "iss": "https://tenant.accounts.ondemand.com",
    "scope": [], "aud": "one", "azp": "x", "cid": "y"})


@pytest.fixture
def server():
    settings = probe.Settings(public_url="https://probe.example.test", push_delay=0.0,
                              webhook_hosts=frozenset({"hook.example.test"}),
                              auth_server="https://auth.example.test")
    srv = probe.make_server(0, settings, host="127.0.0.1")
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _call(srv, method: str, path: str, body=None, headers=None):
    url = f"http://127.0.0.1:{srv.server_address[1]}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    # The real urlopen, also while a test patches the module attribute.
    try:
        with REAL_URLOPEN(req, timeout=5) as resp:
            raw = resp.read()
            return resp.status, dict(resp.headers), json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        raw = err.read()
        return err.code, dict(err.headers), json.loads(raw) if raw else None


REAL_URLOPEN = urllib.request.urlopen


def _send(srv, token: str | None, *, configuration=None, task_id=None, path="/a2a"):
    message = {"kind": "message", "messageId": "m1", "role": "user", "contextId": "ctx-1",
               "parts": [{"kind": "text", "text": TEXT}]}
    if task_id:
        message["taskId"] = task_id
    params = {"message": message}
    if configuration is not None:
        params["configuration"] = configuration
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return _call(srv, "POST", path, {"jsonrpc": "2.0", "id": 1, "method": "message/send",
                                     "params": params}, headers)


def _text_of(task: dict) -> str:
    return task["status"]["message"]["parts"][0]["text"]


def _assert_clean(out: str) -> None:
    for planted in (USER_JWT, CC_JWT, EMAIL, USER_NAME, TEXT, PUSH_TOKEN, "cid-1",
                    "PLANTED"):
        assert planted not in out


def test_message_send_with_user_token(server, capsys):
    status, _, body = _send(server, USER_JWT)
    assert status == 200
    task = body["result"]
    assert task["status"]["state"] == "completed"
    assert _text_of(task) == "probe ok 1"
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("REQ POST /a2a "))
    assert "rpc=message/send" in line
    assert "auth=bearer" in line
    assert "user=yes" in line
    assert "grant_type=authorization_code" in line
    assert "iss_host=x.authentication.eu10.hana.ondemand.com" in line
    assert "scopes=2" in line and "aud_count=3" in line and "azp_is_cid=yes" in line
    assert "claims=aud,azp,cid,email,grant_type,iss,scope,user_name" in line
    assert "params_keys=message" in line
    assert "has_contextId=yes" in line and "has_taskId=no" in line
    assert "authorization" in line  # the header NAME
    _assert_clean(out)


def test_client_credentials_token_is_no_user(server, capsys):
    _send(server, CC_JWT, path="/a2a/agents/probe")
    out = capsys.readouterr().out
    assert "user=no" in out and "grant_type=client_credentials" in out
    assert "iss_host=tenant.accounts.ondemand.com" in out
    assert "azp_is_cid=no" in out and "aud_count=1" in out
    _assert_clean(out)
    lines = probe.summary_lines(server.state)
    assert "WEB_USER_TOKEN no" in lines
    assert "WEB_TOKEN_ISSUER ias" in lines


def test_push_to_host_not_allowed_is_skipped(server, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(probe, "_OPENER", _FakeOpener(calls))
    config = {"blocking": False, "pushNotificationConfig": {
        "url": "https://evil.example.test/hook", "token": PUSH_TOKEN,
        "authentication": {"schemes": ["Bearer"]}}}
    status, _, body = _send(server, USER_JWT, configuration=config)
    assert status == 200 and body["result"]["status"]["state"] == "working"
    server.state.join_pushes(5)
    assert calls == []
    out = capsys.readouterr().out
    assert ("config_keys=blocking,pushNotificationConfig,pushNotificationConfig.authentication,"
            "pushNotificationConfig.authentication.schemes,pushNotificationConfig.token,"
            "pushNotificationConfig.url") in out
    assert "webhook_host=evil.example.test" in out
    _assert_clean(out)
    lines = probe.summary_lines(server.state)
    assert "WEB_PUSH_POSTED skipped" in lines
    assert any(ln.startswith("WEB_PUSH_CONFIG_KEYS blocking,pushNotificationConfig")
               for ln in lines)


class _FakeOpener:
    def __init__(self, calls):
        self.calls = calls

    def open(self, req, timeout=None):
        self.calls.append(req)
        return _Resp()


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b""


def test_push_to_allowed_host_posts_once(server, capsys, monkeypatch):
    calls = []

    monkeypatch.setattr(probe, "_OPENER", _FakeOpener(calls))
    config = {"pushNotificationConfig": {"url": "https://hook.example.test/a2a/x",
                                         "token": PUSH_TOKEN}}
    _send(server, USER_JWT, configuration=config)
    server.state.join_pushes(5)
    assert len(calls) == 1
    req = calls[0]
    assert req.get_method() == "POST"
    assert req.full_url == "https://hook.example.test/a2a/x"
    sent = json.loads(req.data)
    assert sent["status"]["state"] == "completed"
    assert req.get_header("X-a2a-notification-token") == PUSH_TOKEN
    out = capsys.readouterr().out
    assert "PUSH posted status=200" in out
    _assert_clean(out)
    assert "WEB_PUSH_POSTED 200" in probe.summary_lines(server.state)


def test_mcp_without_auth_is_401_with_resource_metadata(server, capsys):
    status, headers, _ = _call(server, "POST", "/mcp",
                               {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert status == 401
    www = headers.get("WWW-Authenticate", "")
    assert www.startswith("Bearer ")
    assert ('resource_metadata="https://probe.example.test/.well-known/'
            'oauth-protected-resource"') in www
    status, _, meta = _call(server, "GET", "/.well-known/oauth-protected-resource")
    assert status == 200
    assert meta == {"resource": "https://probe.example.test/mcp",
                    "authorization_servers": ["https://auth.example.test"]}
    assert "DESKTOP_DISCOVERY yes" in probe.summary_lines(server.state)


def test_mcp_with_auth_initialize_list_call(server, capsys):
    auth = {"Authorization": f"Bearer {USER_JWT}"}
    status, _, body = _call(server, "POST", "/mcp",
                            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {}}, auth)
    assert status == 200
    assert body["result"]["protocolVersion"] == "2025-06-18"
    assert body["result"]["serverInfo"]["name"] == "probe"
    status, _, body = _call(server, "POST", "/mcp",
                            {"jsonrpc": "2.0", "method": "notifications/initialized"}, auth)
    assert status == 202
    status, _, body = _call(server, "POST", "/mcp",
                            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, auth)
    assert [t["name"] for t in body["result"]["tools"]] == ["probe_echo"]
    status, _, body = _call(server, "POST", "/mcp",
                            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "probe_echo", "arguments": {"x": TEXT}}},
                            auth)
    assert body["result"]["content"][0]["text"] == "probe ok"
    out = capsys.readouterr().out
    _assert_clean(out)
    lines = probe.summary_lines(server.state)
    assert "DESKTOP_USER_TOKEN yes" in lines
    assert "DESKTOP_TOKEN_ISSUER xsuaa" in lines
    assert "DESKTOP_DISCOVERY no" in lines


def test_garbage_bearer_does_not_crash(server, capsys):
    status, _, body = _send(server, "abc")
    assert status == 200 and _text_of(body["result"]) == "probe ok 1"
    out = capsys.readouterr().out
    assert "auth=bearer claims=unreadable" in out


def test_unknown_rpc_method(server):
    status, _, body = _call(server, "POST", "/a2a",
                            {"jsonrpc": "2.0", "id": 9, "method": "tasks/get"})
    assert body["error"]["code"] == -32601


def test_agent_card(server, capsys):
    for path in ("/.well-known/agent-card.json",
                 "/a2a/agents/probe/.well-known/agent-card.json"):
        status, _, card = _call(server, "GET", path)
        assert status == 200
        assert card["protocolVersion"] == "0.3.0"
        assert card["capabilities"]["pushNotifications"] is True
        assert [s["id"] for s in card["skills"]] == ["probe"]
        assert card["url"].startswith("https://probe.example.test/a2a")


def test_taskid_on_followup(server):
    _send(server, USER_JWT)
    assert "WEB_TASKID_ON_FOLLOWUP no" in probe.summary_lines(server.state)
    _send(server, USER_JWT, task_id="t-1")
    assert "WEB_TASKID_ON_FOLLOWUP yes" in probe.summary_lines(server.state)


def test_summary_keys_in_order_and_untested():
    state = probe.ProbeState(probe.Settings())
    lines = probe.summary_lines(state)
    assert [ln.split()[0] for ln in lines] == [
        "WEB_USER_TOKEN", "WEB_TOKEN_ISSUER", "WEB_PUSH_CONFIG_KEYS", "WEB_PUSH_POSTED",
        "WEB_TASKID_ON_FOLLOWUP", "DESKTOP_DISCOVERY", "DESKTOP_USER_TOKEN",
        "DESKTOP_TOKEN_ISSUER"]
    assert lines == ["WEB_USER_TOKEN untested", "WEB_TOKEN_ISSUER untested",
                     "WEB_PUSH_CONFIG_KEYS none", "WEB_PUSH_POSTED untested",
                     "WEB_TASKID_ON_FOLLOWUP untested", "DESKTOP_DISCOVERY untested",
                     "DESKTOP_USER_TOKEN untested", "DESKTOP_TOKEN_ISSUER untested"]


@pytest.mark.parametrize("iss,expected", [
    ("https://sub.authentication.eu10.hana.ondemand.com/oauth/token", "xsuaa"),
    ("https://other.example.test/oauth/token", "xsuaa"),
    ("https://t.accounts.ondemand.com", "ias"),
    ("https://t.accounts400.ondemand.com", "ias"),
    ("https://login.example.test/", "other"),
])
def test_issuer_kind(iss, expected):
    assert probe.issuer_kind(iss) == expected


def test_settings_from_env_refuses_bad_values():
    with pytest.raises(probe.ProbeError) as err:
        probe.Settings.from_env({"PROBE_PUSH_DELAY": "soon-ish"})
    assert "soon-ish" not in str(err.value)
    s = probe.Settings.from_env({"PROBE_WEBHOOK_HOSTS": " A.example.test, b.example.test ,",
                                 "PROBE_PUBLIC_URL": "https://p.example.test/"})
    assert s.webhook_hosts == frozenset({"a.example.test", "b.example.test"})
    assert s.public_url == "https://p.example.test"


def test_imports_nothing_from_the_app():
    source = (ROOT / "scripts" / "probe_joule.py").read_text()
    assert not re.search(r"^\s*(from|import)\s+agents\b", source, re.M)
    imported = set(re.findall(r"^\s*(?:from|import)\s+([A-Za-z_][\w]*)", source, re.M))
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}


# --- fix round 1 -----------------------------------------------------------------------


def test_webhook_redirect_is_not_followed():
    """A 3xx is the recorded status; nothing is followed (the push token stays put)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits = []

    class Hook(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return

        def _any(self):
            hits.append((self.command, self.path))
            if self.path == "/hook":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port}/elsewhere")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _any

    srv = HTTPServer(("127.0.0.1", 0), Hook)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        outcome = probe._send_push(f"http://127.0.0.1:{port}/hook", PUSH_TOKEN,
                                   {"kind": "task"})
    finally:
        srv.shutdown()
        srv.server_close()
    assert outcome == "302"
    assert hits == [("POST", "/hook")]


def test_redirect_recorded_through_post_push(capsys, monkeypatch):
    state = probe.ProbeState(probe.Settings())

    class Redirecting:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {}, None)

    monkeypatch.setattr(probe, "_OPENER", Redirecting())
    probe._post_push(state, "https://hook.example.test/x", PUSH_TOKEN, {"kind": "task"})
    assert "PUSH posted status=302" in capsys.readouterr().out
    assert "WEB_PUSH_POSTED 302" in probe.summary_lines(state)


@pytest.mark.parametrize("url", [
    "http://hook.example.test/x",            # not https
    "https://hook.example.test:8443/x",      # off port
    "https://u:p@hook.example.test/x",       # userinfo
    "https://[x/hook",                       # unparseable
])
def test_push_url_refused(server, capsys, monkeypatch, url):
    calls = []
    monkeypatch.setattr(probe, "_OPENER", _FakeOpener(calls))
    status, _, body = _send(server, USER_JWT,
                            configuration={"pushNotificationConfig": {"url": url}})
    assert status == 200 and body["result"]["status"]["state"] == "working"
    server.state.join_pushes(5)
    assert calls == []
    out = capsys.readouterr().out
    assert "PUSH skipped" in out
    assert "u:p" not in out
    assert "WEB_PUSH_POSTED skipped" in probe.summary_lines(server.state)


def test_https_on_443_is_allowed(server, monkeypatch):
    calls = []
    monkeypatch.setattr(probe, "_OPENER", _FakeOpener(calls))
    _send(server, USER_JWT,
          configuration={"pushNotificationConfig": {"url": "https://hook.example.test:443/x"}})
    server.state.join_pushes(5)
    assert len(calls) == 1


def test_hostile_claim_types_do_not_crash(server, capsys):
    token = _jwt({"grant_type": ["client_credentials"], "iss": ["x"],
                  "scope": {"a": 1}, "aud": 7, "email": EMAIL})
    status, _, body = _send(server, token)
    assert status == 200 and _text_of(body["result"]) == "probe ok 1"
    out = capsys.readouterr().out
    assert "grant_type=other" in out and "iss_host=none" in out
    _assert_clean(out)


def test_handler_failure_is_a_fixed_500(server, capsys, monkeypatch):
    def boom(rpc):
        raise RuntimeError(TEXT)

    monkeypatch.setattr(probe, "handle_mcp", boom)
    status, _, _ = _call(server, "POST", "/mcp", {"jsonrpc": "2.0", "id": 1,
                                                 "method": "tools/list"},
                         {"Authorization": f"Bearer {USER_JWT}"})
    assert status == 500
    out = capsys.readouterr().out
    assert "REQ POST /mcp error=handler" in out
    _assert_clean(out)


def test_summary_waits_for_a_pending_push(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(probe, "_OPENER", _FakeOpener(calls))
    state = probe.ProbeState(probe.Settings(push_delay=0.2,
                                            webhook_hosts=frozenset({"hook.example.test"})))
    probe._schedule_push(state, {"url": "https://hook.example.test/x"}, {"kind": "task"})
    assert "WEB_PUSH_POSTED scheduled" in probe.summary_lines(state)
    lines = probe.finish(state, wait=5)
    assert "WEB_PUSH_POSTED 200" in lines and len(calls) == 1


def test_main_prints_summary_on_sigterm():
    import os
    import signal
    import subprocess

    env = {**os.environ, "PORT": "0", "PROBE_PUBLIC_URL": "https://probe.example.test"}
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "probe_joule.py")],
                            env=env, stdout=subprocess.PIPE, text=True)
    try:
        first = proc.stdout.readline()
        port = int(re.search(r"port=(\d+)", first).group(1))
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/a2a", method="POST",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "message/send",
                             "params": {"message": {"parts": []}}}).encode(),
            headers={"Authorization": f"Bearer {USER_JWT}",
                     "Content-Type": "application/json"})
        with REAL_URLOPEN(req, timeout=5) as resp:
            assert resp.status == 200
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0
    lines = out.splitlines()
    i = lines.index("SUMMARY")
    assert lines[i + 1:i + 3] == ["WEB_USER_TOKEN yes", "WEB_TOKEN_ISSUER xsuaa"]
    assert len(lines[i + 1:]) == 8
    _assert_clean(out)


def test_stop_wait_fits_cloud_foundrys_grace_period():
    # CF sends SIGKILL about 10 s after SIGTERM; the summary follows the wait.
    assert 0 < probe.PUSH_WAIT_SECONDS <= 8.0
