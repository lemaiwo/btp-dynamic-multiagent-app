"""Real-backend e2e server of the connector library: the real app with a
scripted model, an in-memory Microsoft Graph and a fake Microsoft sign-in.

TEST-ONLY. Nothing under ``agents/`` or ``app.py`` imports this module, and
the MTA build leaves ``tests/`` out of the archive
(``tests/test_connectors_stream_server.py`` checks both).

Why it exists: the web chat's connector pages and cards were built against
``tests/e2e/webchat_fake_server.py`` (a hand-written mirror of the API) and
the UI5 admin against its ``FakeBackend``. This server runs the *real*
backend -- the admin catalogue, the user's connector routes, the sign-in
through ``/oauth/callback``, the per-turn connector toolsets, the stored
history, the confirmation cards and their executors -- so a browser drives
what the product really does. Only the outside world is replaced:

- **the model**: one pydantic-ai ``FunctionModel`` (with a stream function)
  for every model name (:func:`decide` is its script; it picks the connector
  tool from the user's text: "summar..." reads the mail, "reply" proposes a
  reply, "meeting" proposes a calendar event, "what happened" repeats the
  confirmation outcomes the turn was told, "tools" lists the connector
  tools it was given);
- **Microsoft Graph**: :class:`FakeGraph` (Teams and SharePoint answered by
  ``connectors_stream_fakes_ms.py``, whose download host goes in through
  ``graph_files_download.DOWNLOAD_TRANSPORT``), an ``httpx.MockTransport`` handed
  to the connector code through its own seams (``graph_http.HTTP_TRANSPORT``
  and ``signin.HTTP_TRANSPORT``), so nothing leaves the process; it records
  every call (``GET /_e2e/graph/calls``);
- **the Microsoft sign-in**: ``signin.MICROSOFT_LOGIN`` points at
  :class:`FakeIdp` on this server (``/_e2e/login/<tenant>/oauth2/v2.0/
  authorize`` and ``/token``), which signs in as ``user@example.com`` at once
  (no login page), checks PKCE, the client id and secret and the redirect
  URI, and echoes the scopes as Microsoft does;
- **the signed-in user**: no XSUAA binding, but an :class:`E2EValidator` in
  its place, so the tier rules run as on Cloud Foundry. Every request without
  an ``Authorization`` header gets an unsigned token (:class:`E2EApp`): the
  developer ``local-dev`` (scopes user, developer, admin) by default, the
  basic user ``basic-user@example.org`` (scope user only) while the browser holds the
  cookie ``e2e_user=basic`` (``GET /_e2e/as/basic``; ``/_e2e/as/dev`` goes
  back).

Test-only routes under ``/_e2e`` (outside the app's middleware): the fake
sign-in, ``GET /_e2e/graph/calls`` (``?reset=1`` empties the record),
``GET /_e2e/idp`` (what the fake sign-in saw, no secret),
``GET /_e2e/tokens`` (the token rows: owner, key, label, scope; never a
token), ``GET /_e2e/conversations/{cid}/stored`` (the raw ``parts_json`` and
``model_json`` of each message), ``GET /_e2e/confirmations/{cid}`` (the rows
with status, outcome and expiry), ``POST /_e2e/confirmations/{id}/age``
(sets a pending card's ``expires_at`` one minute in the past: the 30-minute
``confirmations.TTL`` is a constant, so the run ages the row instead),
``GET /_e2e/ms/posts`` (the Teams POSTs) and ``GET /_e2e/ms/puts`` (the
SharePoint upload PUTs).

Start (from the repo root)::

    .venv/Scripts/python tests/e2e/connectors_stream_server.py
    # -> http://127.0.0.1:7934/chat ; admin API /admin/api/connectors

Every start deletes and recreates the SQLite file (``E2E_CONNECTORS_DB``,
default ``<temp dir>/btp-agent-e2e-connectors.db``); a clean shutdown
deletes it again. The process ignores the developer's ``.env`` and any
``DATABASE_URL`` in the environment.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, MutableMapping

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = 7934
BASE = f"http://{HOST}:{PORT}"
DB_FILE = Path(os.environ.get("E2E_CONNECTORS_DB")
               or Path(tempfile.gettempdir()) / "btp-agent-e2e-connectors.db")
NO_SEED = ROOT / "tests" / "e2e" / "_no_connectors_seed.json"  # never exists: empty registry
E2E_PREFIX = "/_e2e"
LOGIN_BASE = f"{BASE}{E2E_PREFIX}/login"

XSAPPNAME = "e2e"
ISSUER = "e2e-connectors"
DEV_PRINCIPAL = "local-dev"
BASIC_PRINCIPAL = "basic-user@example.org"
ACCOUNT = "user@example.com"
# Placeholders of the shape Microsoft gives them; the secret is obviously none.
TENANT = "0b6f1a3e-1111-4c2d-9e8f-123456789abc"
CLIENT_ID = "5d2c4b1a-2222-4e3f-8a9b-abcdef012345"
CLIENT_SECRET = "placeholder-not-a-real-secret"


# What the app reads per request (not only at import), so the test sets them
# in its fixture as well: another test module may have set them at import
# (several set PUBLIC_BASE_URL), and the sign-in's redirect URI follows
# PUBLIC_BASE_URL, which the fake sign-in holds to BASE.
RUNTIME_ENV = {"MCP_URL_ALLOWLIST": "", "PUBLIC_BASE_URL": BASE}
RUNTIME_UNSET = ("VCAP_SERVICES", "VCAP_APPLICATION", "AUTH_REQUIRED", "OIDC_ISSUER",
                 "CHAT_CONNECTORS", "CHAT_MEMORY", "AUTH_TOKEN_HEADER")


def configure_env(environ: MutableMapping[str, str] = os.environ) -> None:
    """Point the app at the throw-away SQLite file and unreachable
    placeholders. Overrides rather than defaults: a developer's shell
    ``DATABASE_URL`` must never receive e2e writes."""
    environ.update(RUNTIME_ENV)
    environ.update({
        "DATABASE_URL": f"sqlite+aiosqlite:///{DB_FILE.as_posix()}",
        # The registry build constructs an AI Core client; nothing calls it.
        "AICORE_CLIENT_ID": "e2e",
        "AICORE_CLIENT_SECRET": "e2e",
        "AICORE_AUTH_URL": "http://127.0.0.1:9",
        "AICORE_BASE_URL": "http://127.0.0.1:9/v2",
        "AICORE_RESOURCE_GROUP": "default",
        "IDE_SEED": "false",
        "DATA_CATALOG_EMBEDDINGS": "0",
    })
    for name in RUNTIME_UNSET:
        environ.pop(name, None)


if __name__ == "__main__":
    # Before anything imports ``agents.db``, which reads DATABASE_URL at import.
    sys.path.insert(0, str(ROOT))
    configure_env()
    import dotenv

    # app.py calls load_dotenv(); a developer's .env must not add an XSUAA
    # binding or anything else to this process.
    dotenv.load_dotenv = lambda *args, **kwargs: False

import base64  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from urllib.parse import urlencode  # noqa: E402

import connectors_stream_fakes_ms as ms  # noqa: E402  (the Teams and SharePoint doubles)
import httpx  # noqa: E402
import jwt  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from pydantic_ai.messages import (  # noqa: E402
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel  # noqa: E402
from sqlalchemy import select, update  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse, RedirectResponse, Response  # noqa: E402
from starlette.routing import Route  # noqa: E402

from agents import auth  # noqa: E402
from agents.connectors import graph_files_download, graph_http, signin  # noqa: E402
from agents.db import (  # noqa: E402
    ChatConfirmation,
    ChatMessage,
    McpOAuthToken,
    SessionLocal,
)

# ---------------------------------------------------------------------------
# The fake Microsoft Graph
# ---------------------------------------------------------------------------
GRAPH_HOST = "graph.microsoft.com"
REPLY_BODY = "REPLY-BODY-MARKER Friday works for me."
MEETING_SUBJECT = "MEETING-SUBJECT-MARKER Project sync"
MEETING_ATTENDEE = "carol@example.org"
MESSAGE_1 = "AAMkAGI2-msg-1"
MESSAGE_2 = "AAMkAGI2-msg-2"
EVENT_1 = "AAMkAGI2-evt-1"
# Words that must never reach a stored part or model_json (subjects, bodies,
# previews, addresses of the fake mailbox).
SECRET_MARKERS = ("SUBJECT-MARKER", "BODY-MARKER", "PREVIEW-MARKER", "alice@example.org",
                  "bob@example.org", "bob.reply@example.org", "dave@example.org")


def _address(address: str, name: str) -> dict[str, Any]:
    return {"emailAddress": {"name": name, "address": address}}


def _messages() -> dict[str, dict[str, Any]]:
    now = datetime.now(timezone.utc)
    stamp = lambda hours: (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {
        MESSAGE_1: {
            "id": MESSAGE_1, "subject": "SUBJECT-MARKER-1 Budget review",
            "from": _address("alice@example.org", "Alice Example"), "replyTo": [],
            "toRecipients": [_address(ACCOUNT, "User Example")],
            "ccRecipients": [_address("dave@example.org", "Dave Example")],
            "receivedDateTime": stamp(2),
            "bodyPreview": "PREVIEW-MARKER-1 Please review the budget",
            "body": {"contentType": "text",
                     "content": "BODY-MARKER-1 Please review the budget before Monday."},
            "isRead": False, "hasAttachments": False,
        },
        MESSAGE_2: {
            "id": MESSAGE_2, "subject": "SUBJECT-MARKER-2 Lunch on Friday",
            "from": _address("bob@example.org", "Bob Example"),
            # The reply goes here, not to the sender the prompt names.
            "replyTo": [_address("bob.reply@example.org", "Bob Example")],
            "toRecipients": [_address(ACCOUNT, "User Example")], "ccRecipients": [],
            "receivedDateTime": stamp(5),
            "bodyPreview": "PREVIEW-MARKER-2 Lunch on Friday?",
            "body": {"contentType": "text", "content": "BODY-MARKER-2 Shall we have lunch?"},
            "isRead": True, "hasAttachments": False,
        },
    }


def _event(event_id: str, subject: str, start: str, end: str,
           attendees: list[str]) -> dict[str, Any]:
    return {
        "id": event_id, "subject": subject, "isOrganizer": True, "isCancelled": False,
        "start": {"dateTime": start, "timeZone": "UTC"},
        "end": {"dateTime": end, "timeZone": "UTC"},
        "attendees": [{"type": "required", "emailAddress": {"address": a, "name": a}}
                      for a in attendees],
        "organizer": _address(ACCOUNT, "User Example"),
        "location": {"displayName": ""}, "isOnlineMeeting": False,
        "changeKey": "ck-1", "@odata.etag": 'W/"ck-1"',
    }


class FakeGraph:
    """An in-memory ``https://graph.microsoft.com/v1.0`` for one mailbox.

    Every request is recorded (method, path, query, JSON body, whether its
    bearer token was one :class:`FakeIdp` issued); a request with any other
    token is a 401, as Graph answers."""

    WRITES = ("POST", "PATCH", "PUT", "DELETE")

    def __init__(self, tokens: set[str]) -> None:
        self.tokens = tokens
        self.calls: list[dict[str, Any]] = []
        self.messages = _messages()
        self.events = {EVENT_1: _event(EVENT_1, "Team stand-up", "2027-01-04T09:00:00.0000000",
                                       "2027-01-04T09:15:00.0000000", [])}
        self._made = 0
        self.ms = ms.MsFakes()  # Teams and SharePoint (connectors_stream_fakes_ms.py)
        self.transport = httpx.MockTransport(self.handle)

    def writes(self) -> list[dict[str, Any]]:
        """The calls that change something (``findMeetingTimes`` and the
        file search read)."""
        return [c for c in self.calls if c["method"] in self.WRITES
                and not c["path"].endswith(("/findMeetingTimes", "/search/query"))]

    def reset(self) -> None:
        self.calls.clear()
        self.ms.reset()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        path = url.path[len("/v1.0"):] if url.path.startswith("/v1.0") else url.path
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = "<not json>"
        header = request.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        authorized = url.host == GRAPH_HOST and url.scheme == "https" and token in self.tokens
        self.calls.append({"method": request.method, "path": path,
                           "params": dict(url.params), "body": body,
                           "authorized": authorized})
        if not authorized:
            return httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}})
        return self.ms.route(request, path, body) or self._route(request.method, path, body)

    def _route(self, method: str, path: str, body: Any) -> httpx.Response:
        if method == "GET" and path == "/me":
            return httpx.Response(200, json={"mail": ACCOUNT, "userPrincipalName": ACCOUNT})
        if method == "GET" and re.fullmatch(r"/me/mailFolders/[^/]+/messages", path):
            fields = ("id", "subject", "from", "receivedDateTime", "bodyPreview", "isRead",
                      "hasAttachments")
            listed = [{k: m[k] for k in fields} for m in self.messages.values()]
            return httpx.Response(200, json={"value": listed})
        found = re.fullmatch(r"/me/messages/([^/]+)(?:/([A-Za-z]+))?", path)
        if found:
            message = self.messages.get(found.group(1))
            action = found.group(2)
            if message is None:
                return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
            if method == "GET" and action is None:
                return httpx.Response(200, json=message)
            if method == "GET" and action == "attachments":
                return httpx.Response(200, json={"value": []})
            if method == "POST" and action in ("reply", "replyAll", "send"):
                return httpx.Response(202)
            if method == "POST" and action in ("createReply", "createReplyAll"):
                return self._draft()
        if method == "POST" and path == "/me/messages":
            return self._draft()
        if method == "POST" and path == "/me/sendMail":
            return httpx.Response(202)
        if method == "GET" and path == "/me/calendarView":
            return httpx.Response(200, json={"value": list(self.events.values())})
        if method == "POST" and path == "/me/findMeetingTimes":
            return httpx.Response(200, json={"meetingTimeSuggestions": []})
        if method == "POST" and path == "/me/events":
            self._made += 1
            event_id = f"AAMkAGI2-evt-new-{self._made}"
            made = _event(event_id, (body or {}).get("subject", ""),
                          ((body or {}).get("start") or {}).get("dateTime", ""),
                          ((body or {}).get("end") or {}).get("dateTime", ""), [])
            self.events[event_id] = made
            return httpx.Response(201, json=made)
        found = re.fullmatch(r"/me/events/([^/]+)(?:/([A-Za-z]+))?", path)
        if found:
            event = self.events.get(found.group(1))
            if event is None:
                return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
            if method == "GET" and found.group(2) is None:
                return httpx.Response(200, json=event)
            if method == "PATCH" and found.group(2) is None:
                return httpx.Response(200, json=event)
            if method == "POST" and found.group(2) == "cancel":
                return httpx.Response(202)
        return httpx.Response(404, json={"error": {"code": "ResourceNotFound"}})

    def _draft(self) -> httpx.Response:
        self._made += 1
        return httpx.Response(201, json={"id": f"AAMkAGI2-draft-{self._made}",
                                         "webLink": "https://outlook.office.com/mail/drafts"})


# ---------------------------------------------------------------------------
# The fake Microsoft sign-in (authorize + token endpoint)
# ---------------------------------------------------------------------------
_GRAPH_SCOPE = "https://graph.microsoft.com/"
_OIDC_SCOPES = ("offline_access", "openid", "profile", "email")


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class FakeIdp:
    """Signs in as :data:`ACCOUNT` at once. Records each request without its
    secret values (``log``)."""

    def __init__(self) -> None:
        self.codes: dict[str, dict[str, Any]] = {}
        self.access_tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.log: list[dict[str, Any]] = []

    @staticmethod
    def echo_scope(requested: str) -> str:
        """Microsoft's echo: the Graph permissions with their resource URL,
        without the OpenID scopes and offline_access."""
        return " ".join(s if s.startswith("https://") else _GRAPH_SCOPE + s
                        for s in requested.split() if s.lower() not in _OIDC_SCOPES)

    def _tokens(self, scope: str) -> dict[str, Any]:
        access = "fake-access-" + secrets.token_hex(8)
        refresh = "fake-refresh-" + secrets.token_hex(8)
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        return {"token_type": "Bearer", "expires_in": 3600, "access_token": access,
                "refresh_token": refresh, "scope": scope}

    async def authorize(self, request: Request) -> Response:
        q = request.query_params
        entry = {"step": "authorize", "tenant": request.path_params["tenant"],
                 "client_id_ok": q.get("client_id") == CLIENT_ID,
                 "response_type": q.get("response_type"),
                 "code_challenge_method": q.get("code_challenge_method"),
                 "redirect_uri": q.get("redirect_uri"), "scope": q.get("scope")}
        self.log.append(entry)
        redirect = q.get("redirect_uri") or ""
        if (not entry["client_id_ok"] or q.get("response_type") != "code"
                or q.get("code_challenge_method") != "S256" or not q.get("code_challenge")
                or not redirect.startswith(BASE + "/") or not q.get("state")):
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        code = "fake-code-" + secrets.token_hex(8)
        self.codes[code] = {"challenge": q["code_challenge"], "redirect_uri": redirect,
                            "scope": q.get("scope") or ""}
        return RedirectResponse(f"{redirect}?{urlencode({'code': code, 'state': q['state']})}",
                                status_code=302)

    async def token(self, request: Request) -> Response:
        form = await request.form()
        grant = form.get("grant_type")
        client_ok = (form.get("client_id") == CLIENT_ID
                     and form.get("client_secret") == CLIENT_SECRET)
        entry = {"step": "token", "grant_type": grant, "client_ok": client_ok}
        self.log.append(entry)
        if not client_ok:
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        if grant == "authorization_code":
            flow = self.codes.pop(str(form.get("code") or ""), None)
            entry["pkce_ok"] = bool(flow) and _s256(str(form.get("code_verifier") or "")) == \
                flow["challenge"]
            entry["redirect_ok"] = bool(flow) and form.get("redirect_uri") == flow["redirect_uri"]
            if not (entry["pkce_ok"] and entry["redirect_ok"]):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            return JSONResponse(self._tokens(self.echo_scope(flow["scope"])))
        if grant == "refresh_token":
            refresh = str(form.get("refresh_token") or "")
            if refresh not in self.refresh_tokens:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            self.refresh_tokens.discard(refresh)
            return JSONResponse(self._tokens(self.echo_scope(str(form.get("scope") or ""))))
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


# ---------------------------------------------------------------------------
# The signed-in user (an XSUAA stand-in)
# ---------------------------------------------------------------------------
class E2EValidator:
    """In place of ``XsuaaValidator``: reads the unsigned tokens of
    :func:`token_for` (issuer :data:`ISSUER`), and nothing else."""

    xsappname = XSAPPNAME

    def validate(self, token: str) -> dict[str, Any]:
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            raise HTTPException(status_code=401, detail="Invalid token") from None
        if claims.get("iss") != ISSUER:
            raise HTTPException(status_code=401, detail="Invalid token")
        return claims

    def has_scope(self, payload: dict[str, Any], scope: str) -> bool:
        scopes = payload.get("scope") or []
        return f"{XSAPPNAME}.{scope}" in scopes or scope in scopes


USERS = {
    "dev": {"user_uuid": DEV_PRINCIPAL, "user_name": DEV_PRINCIPAL, "origin": "e2e",
            "given_name": "Local", "family_name": "Developer",
            "scope": [f"{XSAPPNAME}.user", f"{XSAPPNAME}.developer", f"{XSAPPNAME}.admin"]},
    "basic": {"user_uuid": BASIC_PRINCIPAL, "user_name": BASIC_PRINCIPAL, "origin": "e2e",
              "given_name": "Basic", "family_name": "User", "scope": [f"{XSAPPNAME}.user"]},
}


def token_for(who: str) -> str:
    """An unsigned (alg ``none``) token of one of :data:`USERS`; no secret."""
    return jwt.encode({"iss": ISSUER, **USERS[who]}, key=None, algorithm="none")


# ---------------------------------------------------------------------------
# The scripted model
# ---------------------------------------------------------------------------
OUTCOMES = re.compile(r"<connector-confirmations>(.*?)</connector-confirmations>", re.DOTALL)
CONNECTOR_SUFFIXES = ("_mail_search", "_mail_read", "_mail_send_reply", "_mail_send",
                      "_calendar_list_events", "_calendar_create_event", *ms.SUFFIXES)


def _text(part: UserPromptPart) -> str:
    content = part.content
    if isinstance(content, str):
        return content
    return "\n".join(x for x in content if isinstance(x, str))


def _turn(messages: list[Any]) -> tuple[str, list[tuple[str, Any]]]:
    """The latest user prompt and the tool outcomes after it."""
    prompt, outcomes = "", []
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if isinstance(part, UserPromptPart) and not ms.is_tool_content(part):
                prompt, outcomes = _text(part), []
            elif isinstance(part, ToolReturnPart):
                outcomes.append((part.tool_name, part.content))
            elif isinstance(part, RetryPromptPart):
                outcomes.append(("retry:" + str(part.tool_name), part.content))
    return prompt, outcomes


def _tool(info: AgentInfo, suffix: str) -> str | None:
    return next((t.name for t in info.function_tools if t.name.endswith(suffix)), None)


def _result(outcomes: list[tuple[str, Any]], suffix: str) -> Any:
    for name, result in outcomes:
        if name.endswith(suffix):
            return result
    return None


def decide(messages: list[Any], info: AgentInfo) -> tuple[str, Any, Any]:
    """``("call", tool, args)`` or ``("text", answer, None)``."""
    prompt, outcomes = _turn(messages)
    block = OUTCOMES.search(prompt)
    user = OUTCOMES.sub("", prompt).strip()
    low = user.lower()
    last = outcomes[-1] if outcomes else None
    if last and last[0].startswith("retry:"):
        return ("text", f"The tool call was refused ({last[0][6:]}).", None)
    if last and isinstance(last[1], dict) and isinstance(last[1].get("error"), dict):
        return ("text", f"The tool {last[0]} answered {last[1]['error'].get('code')}.", None)

    if "what happened" in low:
        told = block.group(1).strip() if block else "nothing reported"
        return ("text", f"Outcomes I was told: {told}", None)
    if "tools" in low:
        names = sorted(t.name for t in info.function_tools
                       if t.name.endswith(CONNECTOR_SUFFIXES))
        return ("text", "Connector tools in this turn: " + (", ".join(names) or "none"), None)
    teams_or_files = ms.decide(low, outcomes, messages, info)
    if teams_or_files is not None:
        return teams_or_files
    if "meeting" in low:
        create = _tool(info, "_calendar_create_event")
        if not create:
            return ("text", "No calendar connector is available in this turn.", None)
        if not outcomes:
            return ("call", create, {"subject": MEETING_SUBJECT,
                                     "start": "2027-01-05T10:00:00+01:00",
                                     "end": "2027-01-05T11:00:00+01:00",
                                     "attendees": [MEETING_ATTENDEE]})
        return ("text", "The meeting is ready: confirm or decline it in the card.", None)
    if "summar" in low or "reply" in low:
        search = _tool(info, "_mail_search")
        if not search:
            return ("text", "No mail connector is available in this turn.", None)
        if not outcomes:
            return ("call", search, {"limit": 5})
        listed = _result(outcomes, "_mail_search") or {}
        found = listed.get("messages") if isinstance(listed, dict) else None
        if not found:
            return ("text", "The inbox is empty.", None)
        if "reply" in low:
            reply = _tool(info, "_mail_send_reply")
            if _result(outcomes, "_mail_send_reply") is None:
                if not reply:
                    return ("text", "Sending is not allowed for this mail connector.", None)
                # The second message (Bob's lunch mail); the recipients are
                # the server's to read, whatever the prompt says.
                target = found[1] if len(found) > 1 else found[0]
                return ("call", reply, {"message_id": target["id"], "body": REPLY_BODY})
            return ("text", "The reply is ready: confirm it in the card.", None)
        read = _result(outcomes, "_mail_read")
        if read is None:
            return ("call", _tool(info, "_mail_read"), {"message_id": found[0]["id"]})
        return ("text", f"Summary: {len(found)} messages in the inbox; the newest one has "
                        f"{read.get('body_chars')} characters.", None)
    return ("text", "Hello from the scripted model.", None)


def respond(messages: list[Any], info: AgentInfo) -> ModelResponse:
    kind, a, b = decide(messages, info)
    if kind == "call":
        return ModelResponse(parts=[ToolCallPart(tool_name=a, args=b)])
    return ModelResponse(parts=[TextPart(a)])


async def stream(messages: list[Any], info: AgentInfo):
    kind, a, b = decide(messages, info)
    if kind == "call":
        yield {0: DeltaToolCall(name=a, json_args=json.dumps(b))}
    else:
        yield a


MODEL = FunctionModel(respond, stream_function=stream, model_name="scripted")


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------
def install(graph: FakeGraph, patch: Callable[[Any, str, Any], None] = setattr) -> None:
    """Patch the app's seams: the Graph transport, the Microsoft sign-in
    base, the validator and the model. ``patch`` is ``setattr`` in the
    server, ``monkeypatch.setattr`` in tests."""
    import agents.registry as registry_mod
    import agents.shared as shared
    import agents.webchat.run as run_mod

    patch(graph_http, "HTTP_TRANSPORT", graph.transport)
    patch(graph_files_download, "DOWNLOAD_TRANSPORT", graph.ms.download_transport)
    patch(signin, "HTTP_TRANSPORT", graph.transport)
    patch(signin, "MICROSOFT_LOGIN", LOGIN_BASE)
    patch(auth, "_validator", E2EValidator())
    patch(auth, "_validator_checked", True)
    for module in (shared, registry_mod, run_mod):
        if hasattr(module, "get_model"):
            patch(module, "get_model", lambda name=None: MODEL)
        if hasattr(module, "default_model_name"):
            patch(module, "default_model_name", lambda: "scripted")
    patch(run_mod, "available_models", lambda: ["scripted"])


def connector_bodies() -> list[dict[str, Any]]:
    """The two admin entries of the run: one Microsoft client, so one sign-in."""
    common = {"enabled": True, "audience": "everyone",
              "secret": {"client_secret": CLIENT_SECRET}}
    return [
        {**common, "slug": "work_mail", "type": "outlook_mail", "name": "Work mail",
         "description": "The user's Outlook mailbox.",
         "config": {"tenant": TENANT, "client_id": CLIENT_ID, "allow_send": True}},
        {**common, "slug": "work_calendar", "type": "outlook_calendar",
         "name": "Work calendar", "description": "The user's Outlook calendar.",
         "config": {"tenant": TENANT, "client_id": CLIENT_ID, "allow_write": True}},
    ]


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def control_app(graph: FakeGraph, idp: FakeIdp) -> Starlette:
    """The ``/_e2e`` routes (see the module docstring)."""

    async def calls(request: Request) -> Response:
        answer = {"calls": list(graph.calls), "writes": graph.writes()}
        if request.query_params.get("reset") == "1":
            graph.reset()
        return JSONResponse(answer)

    async def idp_log(request: Request) -> Response:
        return JSONResponse({"log": idp.log})

    async def tokens(request: Request) -> Response:
        async with SessionLocal() as db:
            rows = (await db.execute(select(McpOAuthToken))).scalars().all()
        return JSONResponse({"tokens": [
            {"user_id": r.user_id, "server_key": r.server_key, "account_label": r.account_label,
             "scope": r.scope, "has_refresh_token": bool(r.refresh_token)} for r in rows]})

    async def stored(request: Request) -> Response:
        cid = request.path_params["cid"]
        async with SessionLocal() as db:
            rows = (await db.execute(select(ChatMessage).where(
                ChatMessage.conversation_id == cid).order_by(ChatMessage.position))).scalars()
            return JSONResponse({"messages": [
                {"position": r.position, "role": r.role, "status": r.status,
                 "content": r.content, "parts_json": r.parts_json, "model_json": r.model_json}
                for r in rows]})

    async def confirmations(request: Request) -> Response:
        cid = request.path_params["cid"]
        async with SessionLocal() as db:
            rows = (await db.execute(select(ChatConfirmation).where(
                ChatConfirmation.conversation_id == cid))).scalars().all()
            return JSONResponse({"confirmations": [
                {"id": r.id, "action": r.action, "status": r.status,
                 "outcome_code": r.outcome_code, "expires_at": _iso(r.expires_at),
                 "reported": r.reported, "args": json.loads(r.args_json)} for r in rows]})

    async def age(request: Request) -> Response:
        past = datetime.now(timezone.utc) - timedelta(minutes=1)
        async with SessionLocal() as db:
            done = await db.execute(update(ChatConfirmation).where(
                ChatConfirmation.id == request.path_params["id"],
                ChatConfirmation.status == "pending").values(expires_at=past))
            await db.commit()
        return JSONResponse({"aged": done.rowcount})

    async def as_user(request: Request) -> Response:
        who = request.path_params["who"]
        if who not in USERS:
            return JSONResponse({"error": "dev or basic"}, status_code=404)
        answer = RedirectResponse("/chat", status_code=302)
        answer.set_cookie("e2e_user", who, path="/", samesite="lax")
        return answer

    login = f"{E2E_PREFIX}/login/{{tenant}}/oauth2/v2.0"
    return Starlette(routes=[
        Route(f"{login}/authorize", idp.authorize, methods=["GET"]),
        Route(f"{login}/token", idp.token, methods=["POST"]),
        Route(f"{E2E_PREFIX}/graph/calls", calls, methods=["GET"]),
        Route(f"{E2E_PREFIX}/idp", idp_log, methods=["GET"]),
        Route(f"{E2E_PREFIX}/tokens", tokens, methods=["GET"]),
        Route(f"{E2E_PREFIX}/conversations/{{cid}}/stored", stored, methods=["GET"]),
        Route(f"{E2E_PREFIX}/confirmations/{{cid}}", confirmations, methods=["GET"]),
        Route(f"{E2E_PREFIX}/confirmations/{{id}}/age", age, methods=["POST"]),
        Route(f"{E2E_PREFIX}/as/{{who}}", as_user, methods=["GET"]),
        *ms.routes(graph.ms, E2E_PREFIX),
    ])


def _cookie(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    for key, value in headers:
        if key.lower() != b"cookie":
            continue
        for item in value.decode("latin-1").split(";"):
            k, _, v = item.strip().partition("=")
            if k == name:
                return v
    return None


class E2EApp:
    """``/_e2e/...`` to :func:`control_app`; every other HTTP request gets the
    token of the cookie's user (developer by default) when it carries no
    ``Authorization``, standing in for the approuter's forwarded JWT."""

    def __init__(self, app: Any, graph: FakeGraph, idp: FakeIdp) -> None:
        self.app = app
        self.control = control_app(graph, idp)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(E2E_PREFIX + "/"):
            await self.control(scope, receive, send)
            return
        if scope["type"] == "http":
            headers = list(scope.get("headers") or ())
            if not any(k.lower() == b"authorization" for k, _ in headers):
                who = "basic" if _cookie(headers, "e2e_user") == "basic" else "dev"
                scope = dict(scope)
                scope["headers"] = [*headers,
                                    (b"authorization", f"Bearer {token_for(who)}".encode())]
        await self.app(scope, receive, send)


def _remove_db() -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{DB_FILE}{suffix}").unlink(missing_ok=True)


def main() -> None:
    from contextlib import asynccontextmanager

    import uvicorn

    import app as app_mod  # after configure_env: agents.db reads DATABASE_URL

    _remove_db()
    idp = FakeIdp()
    graph = FakeGraph(idp.access_tokens)
    install(graph)
    app_mod.SEED_FILE = NO_SEED
    app = app_mod.app
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(asgi_app):
        async with original(asgi_app) as state:
            yield state
        from agents.db import engine

        await engine.dispose()
        _remove_db()

    app.router.lifespan_context = lifespan
    port = PORT  # fixed: the fake sign-in and PUBLIC_BASE_URL name it
    print(f"pid {os.getpid()}: connectors e2e backend on http://{HOST}:{port}/chat "
          f"(db {DB_FILE})", flush=True)
    try:
        uvicorn.run(E2EApp(app, graph, idp), host=HOST, port=port, log_level="info")
    finally:
        _remove_db()


if __name__ == "__main__":
    main()
