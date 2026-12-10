"""Receiver probe for SAP Joule: what does Joule send on A2A and on MCP?

A throw-away receiver, pushed as its own Cloud Foundry app (python buildpack,
no ``requirements.txt``: standard library only), that Joule (a BYOA dialog
function, ``agent-request`` to a remote agent) and Joule Work Desktop (an MCP
connector) are pointed at. It answers just enough for each client to go on and
prints what arrived, so the CF log answers the open questions of the design:

  A.  ``WEB_USER_TOKEN``: does Joule call the agent with a USER token (a user
      claim present, ``grant_type`` not ``client_credentials``)?
  A2. ``WEB_TOKEN_ISSUER``: which IdP issued it (``xsuaa`` / ``ias`` / ``other``)?
  A3. ``WEB_PUSH_CONFIG_KEYS``: which keys Joule sends under ``params.configuration``
      when push notifications are on; ``WEB_PUSH_POSTED``: what Joule's webhook
      answered to one ``completed`` task (only to an allow-listed host).
  A4. ``WEB_TASKID_ON_FOLLOWUP``: does a follow-up message carry ``message.taskId``?
  B3. ``DESKTOP_DISCOVERY``: does the MCP client ask
      ``/.well-known/oauth-protected-resource`` after a 401?
      ``DESKTOP_USER_TOKEN`` / ``DESKTOP_TOKEN_ISSUER``: the same token questions
      for the MCP connector.

``DESKTOP_OAUTH`` and ``DESKTOP_REDIRECT_URI`` are recorded by hand: the probe
cannot see the IdP side of a sign-in.

Endpoints:

  GET  /.well-known/agent-card.json, /a2a/agents/probe/.well-known/agent-card.json
       a fixed A2A 0.3.0 card with push notifications on and one skill ``probe``.
  POST /a2a, /a2a/agents/probe   JSON-RPC ``message/send``: a ``completed`` task
       ``probe ok <n>``; with a push config holding a ``url``: a ``working`` task,
       then after ``PROBE_PUSH_DELAY`` seconds ONE ``completed`` task POSTed to that
       url, only when its host is in ``PROBE_WEBHOOK_HOSTS`` and it is https on port
       443 without userinfo. No redirect is followed: a 3xx is the recorded status.
       Every other method: ``-32601``.
  POST /mcp   minimal streamable HTTP (JSON answers): 401 with
       ``WWW-Authenticate: Bearer resource_metadata=...`` without ``Authorization``;
       ``initialize``, ``notifications/initialized`` (202), ``tools/list``
       (``probe_echo``), ``tools/call`` (``probe ok``).
  GET  /.well-known/oauth-protected-resource   the resource metadata.

What it prints, one ``REQ`` line per request: method, a known path (else
``<other>``), the JSON-RPC method, the auth scheme, the sorted header NAMES and,
for a bearer JWT decoded WITHOUT verification (the payload only, never the
signature): the sorted claim KEYS, the host of ``iss``, ``grant_type`` when it
is one of a fixed list, whether a user claim is there, and counts. For
``message/send`` the key names of ``params``, ``params.configuration`` and
``params.message`` and the webhook's host. It NEVER prints a token, a header
value, another claim value, the user's text, an e-mail or a name. On SIGTERM
(``cf stop``) or Ctrl-C it waits up to 12 s for a scheduled push, then prints
the summary block, one ``KEY value`` per line (a push still pending: ``scheduled``).

Settings (environment): ``PORT`` (default 8080), ``PROBE_PUBLIC_URL`` (the app's
https route, used in the card and the resource metadata), ``PROBE_PUSH_DELAY``
(seconds, default 5), ``PROBE_WEBHOOK_HOSTS`` (comma list of host names; empty =
never post), ``PROBE_AUTH_SERVER`` (the authorization server URL the metadata
names).

    PROBE_PUBLIC_URL=https://<route> python scripts/probe_joule.py

Exit code 0 after a normal stop, 2 for a refused setting. Imports nothing from
this app.
"""

from __future__ import annotations

import base64
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

_HOST = re.compile(r"[A-Za-z0-9.-]{1,253}")
_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}")
_HEADER = re.compile(r"[a-z0-9-]{1,64}")
_XSUAA = re.compile(r"\.authentication\.[a-z0-9-]+\.hana\.ondemand\.com$")
_IAS = (".accounts.ondemand.com", ".accounts400.ondemand.com")
GRANT_TYPES = frozenset({
    "client_credentials", "authorization_code", "password",
    "urn:ietf:params:oauth:grant-type:jwt-bearer",
    "urn:ietf:params:oauth:grant-type:token-exchange",
})
USER_CLAIMS = ("user_name", "user_uuid", "email")
MAX_BODY = 1024 * 1024
MCP_PROTOCOL = "2025-06-18"
A2A_PATHS = ("/a2a", "/a2a/agents/probe")
CARD_PATHS = ("/.well-known/agent-card.json", "/a2a/agents/probe/.well-known/agent-card.json")
METADATA_PATH = "/.well-known/oauth-protected-resource"
KNOWN_PATHS = frozenset((*A2A_PATHS, *CARD_PATHS, METADATA_PATH, "/mcp"))
SUMMARY_KEYS = ("WEB_USER_TOKEN", "WEB_TOKEN_ISSUER", "WEB_PUSH_CONFIG_KEYS",
                "WEB_PUSH_POSTED", "WEB_TASKID_ON_FOLLOWUP", "DESKTOP_DISCOVERY",
                "DESKTOP_USER_TOKEN", "DESKTOP_TOKEN_ISSUER")


class ProbeError(Exception):
    """A refused setting; the text is fixed and safe to print."""


def emit(line: str) -> None:
    """One line to stdout, flushed: the CF log is the evidence."""
    print(line, flush=True)


@dataclass(frozen=True)
class Settings:
    public_url: str = "http://localhost:8080"
    push_delay: float = 5.0
    webhook_hosts: frozenset = frozenset()
    auth_server: str = ""

    @classmethod
    def from_env(cls, env) -> "Settings":
        port = env.get("PORT", "8080")
        public = (env.get("PROBE_PUBLIC_URL") or f"http://localhost:{port}").rstrip("/")
        try:
            delay = float(env.get("PROBE_PUSH_DELAY", "5"))
        except ValueError:
            raise ProbeError("PROBE_PUSH_DELAY: not a number of seconds") from None
        if not 0 <= delay <= 300:
            raise ProbeError("PROBE_PUSH_DELAY: must be 0 to 300 seconds")
        hosts = frozenset(h.strip().lower() for h in env.get("PROBE_WEBHOOK_HOSTS", "").split(",")
                          if h.strip())
        if any(not _HOST.fullmatch(h) for h in hosts):
            raise ProbeError("PROBE_WEBHOOK_HOSTS: host names only, comma separated")
        return cls(public_url=public, push_delay=delay, webhook_hosts=hosts,
                   auth_server=env.get("PROBE_AUTH_SERVER", "").strip())


# --- reading what arrived, as names and fixed values only -----------------------------


def issuer_kind(iss: str) -> str:
    """``xsuaa`` / ``ias`` / ``other`` from an ``iss`` value (never printed itself)."""
    try:
        parts = urlsplit(iss)
    except ValueError:
        return "other"
    host = (parts.hostname or "").lower()
    if _XSUAA.search(host) or parts.path.rstrip("/") == "/oauth/token":
        return "xsuaa"
    if host.endswith(_IAS):
        return "ias"
    return "other"


def _safe_key(key) -> str:
    return key if isinstance(key, str) and _KEY.fullmatch(key) else "?"


def _keys(obj) -> list[str]:
    return sorted(_safe_key(k) for k in obj) if isinstance(obj, dict) else []


def _dotted(obj, prefix: str = "", depth: int = 0) -> list[str]:
    """Key names of a dict and its nested dicts, dotted; at most 3 levels, 50 keys."""
    if not isinstance(obj, dict) or depth > 2:
        return []
    out: list[str] = []
    for key in sorted(obj, key=str):
        name = f"{prefix}{_safe_key(key)}"
        out.append(name)
        out.extend(_dotted(obj[key], f"{name}.", depth + 1))
    return out[:50]


def _host_of(url) -> str:
    try:
        host = urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        host = None
    return host.lower() if host and _HOST.fullmatch(host) else "unprintable"


def _claims(token: str) -> dict | None:
    """The JWT payload, decoded WITHOUT verification; ``None`` when it is not one."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


@dataclass
class TokenFacts:
    """What may be printed of a bearer token; nothing here is a claim value but
    the fixed ones (issuer host and kind, a known grant type)."""

    readable: bool
    claim_keys: list[str] = field(default_factory=list)
    iss_host: str = "none"
    issuer: str = "other"
    grant_type: str = "none"
    user: bool = False
    scopes: int = 0
    aud_count: int = 0
    azp_is_cid: bool = False

    def line(self) -> str:
        if not self.readable:
            return "claims=unreadable"
        return (f"claims={','.join(self.claim_keys)} iss_host={self.iss_host} "
                f"grant_type={self.grant_type} user={'yes' if self.user else 'no'} "
                f"scopes={self.scopes} aud_count={self.aud_count} "
                f"azp_is_cid={'yes' if self.azp_is_cid else 'no'}")

    @property
    def is_user_token(self) -> bool:
        return self.readable and self.user and self.grant_type != "client_credentials"


def token_facts(token: str) -> TokenFacts:
    claims = _claims(token)
    if claims is None:
        return TokenFacts(readable=False)
    iss = claims.get("iss")
    grant = claims.get("grant_type")
    scope = claims.get("scope")
    if isinstance(scope, str):
        scope = scope.split()
    aud = claims.get("aud")
    azp, cid = claims.get("azp"), claims.get("cid")
    return TokenFacts(
        readable=True,
        claim_keys=_keys(claims),
        iss_host=_host_of(iss) if isinstance(iss, str) else "none",
        issuer=issuer_kind(iss) if isinstance(iss, str) else "other",
        grant_type=("none" if grant is None else
                    grant if isinstance(grant, str) and grant in GRANT_TYPES else "other"),
        user=any(claims.get(k) for k in USER_CLAIMS),
        scopes=len(scope) if isinstance(scope, list) else 0,
        aud_count=len(aud) if isinstance(aud, list) else (1 if isinstance(aud, str) else 0),
        azp_is_cid=isinstance(azp, str) and bool(azp) and azp == cid,
    )


def _auth_scheme(value: str | None) -> tuple[str, str | None]:
    if not value:
        return "none", None
    scheme, _, rest = value.strip().partition(" ")
    if scheme.lower() == "bearer":
        return "bearer", rest.strip()
    if scheme.lower() == "basic":
        return "basic", None
    return "other", None


def _push_config(configuration) -> dict | None:
    """The push config inside ``params.configuration``: the configuration itself or
    the first nested object that holds a string ``url`` (A2A 0.3.0 names it
    ``pushNotificationConfig``; the probe does not assume the name)."""
    if not isinstance(configuration, dict):
        return None
    if isinstance(configuration.get("url"), str):
        return configuration
    for key in sorted(configuration, key=str):
        value = configuration[key]
        if isinstance(value, dict) and isinstance(value.get("url"), str):
            return value
    return None


# --- state and summary ---------------------------------------------------------------


class ProbeState:
    """What the summary needs, kept under a lock (the server is threaded)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.lock = threading.Lock()
        self.sends = 0
        self.web_tokens: list[TokenFacts] = []
        self.web_calls = 0
        self.push_keys: set[str] = set()
        self.push_posted: str | None = None
        self.taskid_seen = False
        self.mcp_calls = 0
        self.mcp_tokens: list[TokenFacts] = []
        self.discovery = False
        self.pushes: list[threading.Thread] = []

    def join_pushes(self, timeout: float) -> None:
        """Wait for scheduled pushes, at most ``timeout`` seconds in total."""
        deadline = time.monotonic() + timeout
        for thread in list(self.pushes):
            thread.join(max(0.0, deadline - time.monotonic()))

    def push_pending(self) -> bool:
        return any(t.is_alive() for t in self.pushes)


def _token_answers(calls: int, tokens: list[TokenFacts]) -> tuple[str, str]:
    if not calls:
        return "untested", "untested"
    user = "yes" if any(t.is_user_token for t in tokens) else "no"
    readable = [t for t in tokens if t.readable]
    return user, (readable[-1].issuer if readable else "untested")


def summary_lines(state: ProbeState) -> list[str]:
    with state.lock:
        web_user, web_iss = _token_answers(state.web_calls, state.web_tokens)
        desk_user, desk_iss = _token_answers(state.mcp_calls, state.mcp_tokens)
        taskid = "yes" if state.taskid_seen else ("no" if state.sends else "untested")
        values = {
            "WEB_USER_TOKEN": web_user,
            "WEB_TOKEN_ISSUER": web_iss,
            "WEB_PUSH_CONFIG_KEYS": ",".join(sorted(state.push_keys)) or "none",
            "WEB_PUSH_POSTED": state.push_posted or (
                "scheduled" if state.push_pending() else "untested"),
            "WEB_TASKID_ON_FOLLOWUP": taskid,
            "DESKTOP_DISCOVERY": ("yes" if state.discovery else
                                  ("no" if state.mcp_calls else "untested")),
            "DESKTOP_USER_TOKEN": desk_user,
            "DESKTOP_TOKEN_ISSUER": desk_iss,
        }
    return [f"{key} {values[key]}" for key in SUMMARY_KEYS]


# --- answers ---------------------------------------------------------------------------


def agent_card(settings: Settings, path: str) -> dict:
    base = path[: -len("/.well-known/agent-card.json")] or "/a2a"
    return {
        "protocolVersion": "0.3.0", "name": "probe", "version": "0.0.1",
        "description": "Receiver probe: records what a client sends.",
        "url": settings.public_url + base, "preferredTransport": "JSONRPC",
        "capabilities": {"streaming": False, "pushNotifications": True},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "probe", "name": "probe", "description": "Answers probe ok.",
                    "tags": ["probe"]}],
    }


def _task(task_id: str, context_id: str, state: str, text: str | None) -> dict:
    task = {"kind": "task", "id": task_id, "contextId": context_id,
            "status": {"state": state}}
    if text is not None:
        message = {"kind": "message", "role": "agent", "messageId": str(uuid.uuid4()),
                   "parts": [{"kind": "text", "text": text}]}
        task["status"]["message"] = message
        task["artifacts"] = [{"artifactId": str(uuid.uuid4()),
                              "parts": [{"kind": "text", "text": text}]}]
    return task


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow nothing: the default opener re-sends a redirected POST as a GET to any
    host, custom headers (the push token) included. A 3xx is the recorded status."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: PLR0913
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _send_push(url: str, token, task: dict) -> str:
    """POST the task once, no redirect followed; the HTTP status as text."""
    req = urllib.request.Request(url, data=json.dumps(task).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    if isinstance(token, str) and token:
        req.add_header("X-A2A-Notification-Token", token)
    try:
        with _OPENER.open(req, timeout=10) as resp:
            return str(resp.status)
    except urllib.error.HTTPError as err:
        err.close()
        return str(err.code)


def _post_push(state: ProbeState, url: str, token, task: dict) -> None:
    """Send ONE completed task to the webhook; print and record only the status."""
    try:
        outcome = _send_push(url, token, task)
    except Exception as err:  # noqa: BLE001 - the class is the evidence
        emit(f"PUSH failed error={type(err).__name__}")
        with state.lock:
            state.push_posted = "error"
        return
    emit(f"PUSH posted status={outcome}")
    with state.lock:
        state.push_posted = outcome


def _schedule_push(state: ProbeState, push: dict, task: dict) -> None:
    url = push.get("url")
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        host = (parts.hostname or "").lower() if parts else ""
        port = parts.port if parts else None
    except ValueError:
        parts, host, port = None, "", None
    if (not parts or parts.scheme != "https" or port not in (None, 443)
            or parts.username is not None or parts.password is not None
            or host not in state.settings.webhook_hosts):
        emit("PUSH skipped reason=host_not_allowed")
        with state.lock:
            if state.push_posted is None:
                state.push_posted = "skipped"
        return
    timer = threading.Timer(state.settings.push_delay, _post_push,
                            args=(state, url, push.get("token"), task))
    timer.daemon = True
    with state.lock:
        state.pushes.append(timer)
    timer.start()


def handle_a2a(state: ProbeState, rpc: dict, facts: list[str]) -> dict:
    rid = rpc.get("id")
    if rpc.get("method") != "message/send":
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": "Method not found"}}
    params = rpc.get("params") if isinstance(rpc.get("params"), dict) else {}
    message = params.get("message") if isinstance(params.get("message"), dict) else {}
    configuration = params.get("configuration")
    push = _push_config(configuration)
    config_keys = _dotted(configuration)
    has_task = isinstance(message.get("taskId"), str) and bool(message.get("taskId"))
    context = message.get("contextId")
    has_context = isinstance(context, str) and bool(context)
    facts.append(f"params_keys={','.join(_keys(params))}")
    facts.append(f"config_keys={','.join(config_keys)}")
    facts.append(f"message_keys={','.join(_keys(message))}")
    facts.append(f"has_taskId={'yes' if has_task else 'no'}")
    facts.append(f"has_contextId={'yes' if has_context else 'no'}")
    if push is not None:
        facts.append(f"webhook_host={_host_of(push.get('url'))}")
    with state.lock:
        state.sends += 1
        n = state.sends
        state.taskid_seen = state.taskid_seen or has_task
        if push is not None:
            state.push_keys.update(config_keys)
    task_id = str(uuid.uuid4())
    context_id = context if has_context and len(context) <= 200 else str(uuid.uuid4())
    if push is None:
        return {"jsonrpc": "2.0", "id": rid,
                "result": _task(task_id, context_id, "completed", f"probe ok {n}")}
    _schedule_push(state, push, _task(task_id, context_id, "completed", f"probe ok {n}"))
    return {"jsonrpc": "2.0", "id": rid, "result": _task(task_id, context_id, "working", None)}


def handle_mcp(rpc: dict) -> dict | None:
    rid, method = rpc.get("id"), rpc.get("method")
    if method == "initialize":
        result = {"protocolVersion": MCP_PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "probe", "version": "0.0.1"}}
    elif isinstance(method, str) and method.startswith("notifications/"):
        return None
    elif method == "tools/list":
        result = {"tools": [{"name": "probe_echo", "description": "Answers probe ok.",
                             "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "probe ok"}], "isError": False}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


# --- the server ------------------------------------------------------------------------


class ProbeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, state: ProbeState) -> None:
        super().__init__(address, ProbeHandler)
        self.state = state


class ProbeHandler(BaseHTTPRequestHandler):
    server: ProbeServer
    server_version = "probe"
    sys_version = ""

    def log_message(self, format, *args) -> None:  # noqa: A002 - the path may hold a query
        return

    # -- helpers --
    def _path(self) -> str:
        path = urlsplit(self.path).path
        return path if path in KNOWN_PATHS else "<other>"

    def _answer(self, status: int, body=None, headers: dict | None = None) -> None:
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _line(self, path: str, rpc_method, facts: list[str]) -> str:
        names = sorted({n.lower() if _HEADER.fullmatch(n.lower()) else "?"
                        for n in self.headers.keys()})
        method = rpc_method if isinstance(rpc_method, str) and _KEY.fullmatch(
            rpc_method.replace("/", "_")) else ("-" if rpc_method is None else "?")
        auth, _ = _auth_scheme(self.headers.get("Authorization"))
        token = self._token()
        parts = [f"REQ {self.command} {path} rpc={method} auth={auth}"]
        if token is not None:
            parts.append(token.line())
        parts.append(f"headers={','.join(names)}")
        return " ".join([*parts, *facts])

    def _token(self) -> TokenFacts | None:
        scheme, token = _auth_scheme(self.headers.get("Authorization"))
        return token_facts(token or "") if scheme == "bearer" else None

    def _read_rpc(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            return None, 413
        try:
            rpc = json.loads(self.rfile.read(length) or b"null")
        except (ValueError, UnicodeDecodeError):
            return None, 400
        return (rpc, 200) if isinstance(rpc, dict) else (None, 400)

    # -- verbs --
    def _guarded(self, verb) -> None:
        """Whatever a request holds, the probe answers: a fixed line and a 500."""
        try:
            verb()
        except Exception:  # noqa: BLE001 - nothing of the request is printed
            emit(f"REQ {self.command} {self._path()} error=handler")
            try:
                self._answer(500, {"error": "probe_failed"})
            except Exception:  # noqa: BLE001 - headers may already be out
                pass

    def do_GET(self) -> None:  # noqa: N802
        self._guarded(self._get)

    def do_POST(self) -> None:  # noqa: N802
        self._guarded(self._post)

    def _get(self) -> None:
        path, state = self._path(), self.server.state
        emit(self._line(path, None, []))
        if path in CARD_PATHS:
            self._answer(200, agent_card(state.settings, path))
        elif path == METADATA_PATH:
            with state.lock:
                state.discovery = True
            servers = [state.settings.auth_server] if state.settings.auth_server else []
            self._answer(200, {"resource": state.settings.public_url + "/mcp",
                               "authorization_servers": servers})
        elif path == "/mcp":
            self._answer(405, {"error": "method_not_allowed"}, {"Allow": "POST"})
        else:
            self._answer(404, {"error": "not_found"})

    def _post(self) -> None:
        path, state = self._path(), self.server.state
        rpc, status = self._read_rpc()
        facts: list[str] = []
        token = self._token()
        rpc_method = rpc.get("method") if rpc else None
        if path in A2A_PATHS:
            with state.lock:
                state.web_calls += 1
                if token is not None:
                    state.web_tokens.append(token)
            if rpc is None:
                emit(self._line(path, rpc_method, facts))
                self._answer(status if status == 413 else 200,
                             {"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "Parse error"}})
                return
            answer = handle_a2a(state, rpc, facts)
            emit(self._line(path, rpc_method, facts))
            self._answer(200, answer)
        elif path == "/mcp":
            with state.lock:
                state.mcp_calls += 1
                if token is not None:
                    state.mcp_tokens.append(token)
            emit(self._line(path, rpc_method, facts))
            if not self.headers.get("Authorization"):
                meta = state.settings.public_url + METADATA_PATH
                self._answer(401, {"error": "unauthorized"},
                             {"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'})
                return
            if rpc is None:
                self._answer(status if status == 413 else 400,
                             {"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "Parse error"}})
                return
            answer = handle_mcp(rpc)
            if answer is None:
                self._answer(202)
            else:
                self._answer(200, answer)
        else:
            emit(self._line(path, rpc_method, facts))
            self._answer(404, {"error": "not_found"})


# Cloud Foundry kills an app about 10 s after SIGTERM: the wait for pushes
# still scheduled must end before that, or the summary is lost on `cf stop`.
PUSH_WAIT_SECONDS = 8.0


def finish(state: ProbeState, wait: float = PUSH_WAIT_SECONDS) -> list[str]:
    """The summary, after waiting (bounded) for pushes still scheduled; a push that
    did not go out in that time reads ``scheduled``."""
    state.join_pushes(wait)
    return summary_lines(state)


def make_server(port: int, settings: Settings, host: str = "0.0.0.0") -> ProbeServer:
    return ProbeServer((host, port), ProbeState(settings))


def main(env=os.environ) -> int:
    try:
        settings = Settings.from_env(env)
        port = int(env.get("PORT", "8080"))
        if not 0 <= port <= 65535:
            raise ValueError
    except ProbeError as err:
        print(f"refused: {err}", file=sys.stderr)
        return 2
    except ValueError:
        print("refused: PORT: not a port number", file=sys.stderr)
        return 2
    server = make_server(port, settings)

    def _stop(signum, frame):  # noqa: ARG001
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    emit(f"probe listening port={server.server_address[1]}")
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()
        emit("SUMMARY")
        for line in finish(server.state):
            emit(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
