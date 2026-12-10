"""The OAuth authorization server of the Joule Work MCP server: a facade in
front of XSUAA, on the app's own public host.

**Why a facade.** An external MCP client cannot sign a user in against XSUAA
directly: XSUAA has no dynamic client registration, its redirect URIs cover
only this landscape's own hosts, and ``XsuaaValidator`` accepts only tokens
issued to this app's own client. So the app is the authorization server the
client sees (RFC 8414 metadata, RFC 7591 registration, authorize, token) and
XSUAA only ever redirects back to this app (``/mcp/oauth/callback``), which
uses the app's own XSUAA client. The design follows the MIT-licensed library
``@arc-mcp/xsuaa-auth`` (re-implemented here, not ported): stateless signed
envelopes, the client's PKCE challenge forwarded to XSUAA, a browser approval
page, refresh tokens bound to the client.

**Stateless.** Nothing is kept between requests: every value handed out is
``base64url(JSON) + "." + base64url(HMAC-SHA256)`` under a key of its own
(:func:`Facade.key`, one label per purpose) derived from one secret:
``JOULE_MCP_SIGNING_SECRET`` when set (at least 32 bytes; a shorter value
switches the facade off with one WARNING), else the XSUAA client secret of
the binding. Any app instance with the same secret and the same public URL
can serve any step, so it is safe with several instances. Rotating the secret
ends every registration, flow and refresh token at once.

- **Client ids** (``jmc.``): the sorted redirect URIs, the client name (cut
  to 100 characters) and the issue time; ``JOULE_MCP_DCR_TTL_SECONDS``
  (default 30 days, ``0`` = no expiry) bounds them.
- **State** sent to XSUAA (``FLOW_TTL`` 600 s): the client's redirect URI and
  state, a digest of its client id, and the browser binding. Only base64url
  characters and ``.``: XSUAA echoes a literal ``+`` in ``state``, which a
  client then reads as a space.
- **Codes** (``jmcode.``, ``CODE_TTL`` 120 s): XSUAA's code bound to the
  client id and redirect URI. No token is fetched at the callback; the token
  endpoint exchanges XSUAA's code with the client's ``code_verifier`` (XSUAA
  checks PKCE against the forwarded challenge and that the code is used once).
- **Refresh tokens** (``jmrt.``): XSUAA's refresh token bound to the client
  id (and to the XSUAA URL and client id through the key); a raw or foreign
  one is refused before XSUAA is asked; a rotation keeps the binding.

**The redirect allow-list** ``JOULE_MCP_REDIRECT_URIS`` (comma-separated, not
in the descriptor): an open registration lets an attacker register their own
redirect URI and send a signed-in user a link; XSUAA would issue without
asking, and the code would go to the attacker. Default EMPTY: every
registration is refused. An entry is an exact ``https`` URI; an ``https`` URI
ending in ``*`` (same scheme, host and port, path prefix: a STRING prefix, so
write it ending in ``/``: ``https://a.example/cb*`` also admits ``/cbevil`` on
that host);
``http://localhost:*`` or ``http://127.0.0.1:*`` (that loopback host, any
port); an exact custom-scheme URI or ``<scheme>:*`` for a native client.
Userinfo and fragments are always refused, and so are dot segments in a path.
It is checked at registration and again at every later step. A refused
registration logs one WARNING with the scheme and host of each refused URI,
never its path or query, so an operator can learn the client's callback host.

**The approval page** (MCP's confused-deputy rule: all clients share one
XSUAA client, and XSUAA does not ask the user again). ``GET`` authorize shows
the server's origin, the client's name marked unverified, the full return
address and what is granted; Approve and Deny are native forms, no script.
The form is bound to a host-only ``HttpOnly`` ``Secure`` ``SameSite=Lax``
cookie and to the exact request (HMAC), the ``POST`` must carry this server's
``Origin``; Approve sets a second cookie (600 s) whose digest is in the state,
so the callback runs only in the browser that approved. The CSP has no
``form-action``: that directive also blocks the redirect to XSUAA that follows
the form in Chromium and WebKit (the library documents the same).

**Scope.** XSUAA is asked for ``<xsappname>.joule openid`` only: the token a
client receives must not carry ``admin``, ``developer``, ``user``, ``invoke``
or ``a2a`` (a token requested without a scope list carries every scope the
user holds). Every token is validated with the app's validator and must be a
user token with the ``joule`` scope before it is handed out.

**What leaves.** Errors are fixed texts; nothing a caller sent is echoed; the
log names a step and a status or exception class, never a token, code,
verifier, state, client id or query string. Without XSUAA (local dev) every
route answers 404. Never run against a real XSUAA or MCP client.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from agents import auth, joule_mcp
from agents.bitbucket_tools import install_request_log_filter, request_log_quiet
from agents.joule_oauth_envelopes import MAX_ENVELOPE, b64e, digest, open_sealed, seal
from agents.joule_oauth_pages import PAGE_HEADERS, consent_page, sign_in_failed
from agents.joule_oauth_redirects import (
    REDIRECT_ENV,
    allowed_redirect,
    where,
    with_params,
)

logger = logging.getLogger(__name__)

AS_METADATA_PATH = "/.well-known/oauth-authorization-server"
REGISTER_PATH = "/mcp/oauth/register"
AUTHORIZE_PATH = "/mcp/oauth/authorize"
TOKEN_PATH = "/mcp/oauth/token"
CALLBACK_PATH = "/mcp/oauth/callback"
FACADE_PATHS = frozenset({REGISTER_PATH, AUTHORIZE_PATH, TOKEN_PATH, CALLBACK_PATH})

SIGNING_SECRET_ENV = "JOULE_MCP_SIGNING_SECRET"
DCR_TTL_ENV = "JOULE_MCP_DCR_TTL_SECONDS"
DEFAULT_DCR_TTL = 30 * 24 * 3600
MIN_SECRET_BYTES = 32

FLOW_TTL = 600
CODE_TTL = 120
MAX_BODY = 16 * 1024
MAX_URIS = 5
MAX_CLIENT_NAME = 100
MAX_CLIENT_ID = 4096
MAX_STATE = 512
MAX_UAA_ANSWER = 64 * 1024
UAA_TIMEOUT = 15.0

LACKS_ROLE = "The user lacks the Agent Joule User role"
_GRANT_TYPES = ["authorization_code", "refresh_token"]
_CHALLENGE = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_VERIFIER = _CHALLENGE
_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_CONSENT_ID = re.compile(r"[a-f0-9]{16}")

# Tests replace these: the clock (epoch seconds) and XSUAA's transport.
_now = time.time
_transport: httpx.AsyncBaseTransport | None = None
_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Facade:
    base: str
    origin: str
    uaa_url: str
    client_id: str
    client_secret: str
    xsappname: str
    secret: bytes

    def key(self, label: str) -> bytes:
        return hmac.new(self.secret, label.encode(), hashlib.sha256).digest()

    @property
    def scope(self) -> str:
        return f"{self.xsappname}.joule openid"

    @property
    def callback(self) -> str:
        return self.base + CALLBACK_PATH

    @property
    def resource(self) -> str:
        return self.base + joule_mcp.MOUNT_PATH

    @property
    def secure(self) -> bool:
        return self.base.startswith("https://")


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def facade() -> Facade | None:
    """The facade's settings, or ``None`` (every route answers 404): no
    XSUAA binding with ``url``, ``clientid`` and ``clientsecret`` (an x509
    binding has no secret), no usable public base, a base with a path (the
    RFC 8414 document would not be at the root), or a signing secret that is
    too short."""
    creds = auth.get_xsuaa_credentials() or {}
    uaa_url, client_id, client_secret = (_str(creds.get(k)) for k in
                                         ("url", "clientid", "clientsecret"))
    if not (uaa_url and client_id and client_secret) or not uaa_url.startswith("https://"):
        return None
    base = joule_mcp._base_url()
    if not base:
        return None
    parts = urlsplit(base)
    if parts.path not in ("", "/"):
        _warn_once("base-path", "Joule MCP OAuth: the public base URL has a path; "
                   "the authorization server is off")
        return None
    secret = (os.environ.get(SIGNING_SECRET_ENV) or "").strip()
    if secret and len(secret.encode()) < MIN_SECRET_BYTES:
        _warn_once("short-secret", "Joule MCP OAuth: %s is shorter than %d bytes; "
                   "the authorization server is off", SIGNING_SECRET_ENV, MIN_SECRET_BYTES)
        return None
    return Facade(
        base=base, origin=_origin(parts), uaa_url=uaa_url.rstrip("/"),
        client_id=client_id, client_secret=client_secret,
        xsappname=_str(creds.get("xsappname")) or auth.get_xsappname(),
        secret=(secret or client_secret).encode(),
    )


def _origin(parts: Any) -> str:
    """The origin a browser sends for this base: scheme and host in lower
    case, the port only when it is not the scheme's default (a base spelled
    with ``:443`` would otherwise never equal the ``Origin`` header, and every
    Approve would be refused)."""
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is None or (parts.scheme, port) in (("https", 443), ("http", 80)):
        return f"{parts.scheme}://{host}"
    return f"{parts.scheme}://{host}:{port}"


def enabled() -> bool:
    return facade() is not None


def is_facade_path(path: str) -> bool:
    """The anonymous routes of the facade (the metadata is under
    ``/.well-known/``, which the middleware already serves anonymously)."""
    return path in FACADE_PATHS


def _dcr_ttl() -> int:
    raw = (os.environ.get(DCR_TTL_ENV) or "").strip()
    if not raw:
        return DEFAULT_DCR_TTL
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        _warn_once("dcr-ttl", "Joule MCP OAuth: %s is not a whole number >= 0; "
                   "using the default", DCR_TTL_ENV)
        return DEFAULT_DCR_TTL
    return value


# ---------------------------------------------------------------------------
# Signed envelopes
# ---------------------------------------------------------------------------
def _fresh(payload: dict[str, Any], key: str = "exp") -> bool:
    exp = payload.get(key)
    return isinstance(exp, int) and not isinstance(exp, bool) and exp > int(_now())


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Client:
    client_id: str
    redirect_uris: tuple[str, ...]
    name: str


def _client_name(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    kept = "".join(c for c in value if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp"))
    return " ".join(kept.split())[:MAX_CLIENT_NAME]


def lookup_client(fac: Facade, client_id: Any) -> Client | None:
    """The client of a ``client_id`` this facade issued, still within its
    TTL, whose every redirect URI the allow-list still admits."""
    payload = open_sealed(fac.key("joule-mcp/dcr-client/v1"), client_id, "jmc.", MAX_CLIENT_ID)
    if payload is None:
        return None
    uris, iat, name = payload.get("r"), payload.get("iat"), payload.get("n", "")
    if (not isinstance(uris, list) or not 1 <= len(uris) <= MAX_URIS
            or not isinstance(iat, int) or not isinstance(name, str)):
        return None
    now = int(_now())
    ttl = _dcr_ttl()
    if iat > now + 60 or (ttl and now >= iat + ttl):
        return None
    if not all(allowed_redirect(u) for u in uris):
        return None
    return Client(client_id, tuple(uris), name)


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_NOT_FOUND = {"detail": "Not found"}


def _not_found() -> JSONResponse:
    return JSONResponse(_NOT_FOUND, status_code=404)


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description},
                        status_code=status, headers=dict(_NO_STORE))


def _redirect(url: str, status: int = 302) -> RedirectResponse:
    return RedirectResponse(url, status_code=status, headers={
        **_NO_STORE, "Referrer-Policy": "no-referrer"})


def _to_client(fac: Facade, redirect_uri: str, params: dict[str, str],
               state: str | None, status: int = 302) -> RedirectResponse:
    """Back to the client, always with RFC 9207's ``iss``."""
    out = dict(params)
    if state is not None:
        out["state"] = state
    out["iss"] = fac.base
    return _redirect(with_params(redirect_uri, out), status)


async def _read_body(request: Request) -> bytes | None:
    """The body up to ``MAX_BODY`` bytes, else ``None``."""
    declared = request.headers.get("content-length")
    if declared and (not declared.isdigit() or int(declared) > MAX_BODY):
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_form(request: Request) -> dict[str, str] | None:
    """A form body as a dict, or ``None``: not a form, too large, not UTF-8,
    or a parameter sent twice (RFC 6749, section 3.1)."""
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        return None
    body = await _read_body(request)
    if body is None:
        return None
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
    except (UnicodeDecodeError, ValueError):
        return None
    form: dict[str, str] = {}
    for key, value in pairs:
        if key in form:
            return None
        form[key] = value
    return form


router = APIRouter()


# ---------------------------------------------------------------------------
# Metadata (RFC 8414)
# ---------------------------------------------------------------------------
@router.get(AS_METADATA_PATH, include_in_schema=False)
async def authorization_server_metadata() -> Response:
    """Only at the root form: the issuer is the public base without a path,
    so RFC 8414 puts the document here (the MCP SDK's client asks here)."""
    fac = facade()
    if fac is None:
        return _not_found()
    return JSONResponse({
        "issuer": fac.base,
        "authorization_endpoint": fac.base + AUTHORIZE_PATH,
        "token_endpoint": fac.base + TOKEN_PATH,
        "registration_endpoint": fac.base + REGISTER_PATH,
        "response_types_supported": ["code"],
        "grant_types_supported": _GRANT_TYPES,
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [f"{fac.xsappname}.joule", "openid"],
        "authorization_response_iss_parameter_supported": True,
    })


# ---------------------------------------------------------------------------
# Registration (RFC 7591, public clients)
# ---------------------------------------------------------------------------
_BAD_METADATA = "The client metadata is not valid."
_BAD_REDIRECT = "A redirect URI is not allowed by this server."


@router.post(REGISTER_PATH, include_in_schema=False)
async def register(request: Request) -> Response:
    fac = facade()
    if fac is None:
        return _not_found()
    body = await _read_body(request)
    try:
        data = json.loads(body) if body is not None else None
    except (ValueError, RecursionError):  # 16 KB of "[" is too deep for json
        data = None
    if not isinstance(data, dict):
        return _oauth_error("invalid_client_metadata", _BAD_METADATA)
    uris, name = data.get("redirect_uris"), data.get("client_name", "")
    if (not isinstance(uris, list) or not 1 <= len(uris) <= MAX_URIS
            or not all(isinstance(u, str) for u in uris) or not isinstance(name, str)):
        return _oauth_error("invalid_client_metadata", _BAD_METADATA)
    refused = [u for u in uris if not allowed_redirect(u)]
    if refused:
        logger.warning("Joule MCP OAuth: registration refused, redirect URI(s) not in %s: %s",
                       REDIRECT_ENV, ", ".join(where(u) for u in refused))
        return _oauth_error("invalid_redirect_uri", _BAD_REDIRECT)
    iat = int(_now())
    payload: dict[str, Any] = {"r": sorted(set(uris)), "iat": iat}
    clean_name = _client_name(name)
    if clean_name:
        payload["n"] = clean_name
    client_id = seal(fac.key("joule-mcp/dcr-client/v1"), payload, "jmc.")
    if len(client_id) > MAX_CLIENT_ID:
        return _oauth_error("invalid_client_metadata", _BAD_METADATA)
    ttl = _dcr_ttl()
    answer: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": iat,
        "client_id_expires_at": iat + ttl if ttl else 0,
        "redirect_uris": payload["r"],
        "token_endpoint_auth_method": "none",
        "grant_types": _GRANT_TYPES,
        "response_types": ["code"],
    }
    if clean_name:
        answer["client_name"] = clean_name
    return JSONResponse(answer, status_code=201, headers=dict(_NO_STORE))


# ---------------------------------------------------------------------------
# Authorize: the request, the approval page, the decision
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AuthzRequest:
    client: Client
    redirect_uri: str
    code_challenge: str
    state: str | None
    resource: str | None

    def fields(self) -> dict[str, str]:
        out = {"client_id": self.client.client_id, "redirect_uri": self.redirect_uri,
               "response_type": "code", "code_challenge": self.code_challenge,
               "code_challenge_method": "S256"}
        if self.state is not None:
            out["state"] = self.state
        if self.resource is not None:
            out["resource"] = self.resource
        return out


def _single(params: list[tuple[str, str]]) -> tuple[dict[str, str], set[str]]:
    values: dict[str, str] = {}
    repeated: set[str] = set()
    for key, value in params:
        if key in values:
            repeated.add(key)
        values[key] = value
    return values, repeated


def _parse_authz(fac: Facade, params: list[tuple[str, str]]) -> AuthzRequest | Response:
    """An authorization request, or the answer to a bad one: a page for a
    bad client or redirect URI (never a redirect to an address that is not
    the client's), else a redirect to the client with the error."""
    values, repeated = _single(params)
    if repeated & {"client_id", "redirect_uri"}:
        return sign_in_failed()
    client = lookup_client(fac, values.get("client_id"))
    redirect_uri = values.get("redirect_uri")
    if client is None or redirect_uri not in client.redirect_uris:
        return sign_in_failed()
    state = values.get("state")
    if state is not None and (len(state) > MAX_STATE or "state" in repeated):
        return _to_client(fac, redirect_uri, {"error": "invalid_request"}, None)

    def fail(error: str, text: str) -> Response:
        return _to_client(fac, redirect_uri, {"error": error, "error_description": text}, state)

    if repeated:
        return fail("invalid_request", "A parameter was sent more than once.")
    if values.get("response_type") != "code":
        return fail("unsupported_response_type", "Only the code flow is supported.")
    if values.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(
            values.get("code_challenge") or ""):
        return fail("invalid_request", "PKCE with S256 is required.")
    resource = values.get("resource")
    if resource is not None and resource != fac.resource:
        return fail("invalid_target", "The requested resource is not this server.")
    return AuthzRequest(client, redirect_uri, values["code_challenge"], state, resource)


def _cookie_names(fac: Facade, consent_id: str) -> tuple[str, str]:
    prefix = "__Host-" if fac.secure else ""
    return f"{prefix}jmcp-consent-{consent_id}", f"{prefix}jmcp-state-{consent_id}"


def _set_cookie(fac: Facade, response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(name, value, max_age=max_age, path="/", secure=fac.secure,
                        httponly=True, samesite="lax")


def _read_nonce(request: Request, name: str) -> str | None:
    """The cookie ``name`` when it is there exactly once with a nonce's form
    (a second one, shadowing by path or domain, is refused)."""
    values = [part.strip()[len(name) + 1:]
              for part in (request.headers.get("cookie") or "").split(";")
              if part.strip().startswith(name + "=")]
    return values[0] if len(values) == 1 and _NONCE.fullmatch(values[0]) else None


def _proof(fac: Facade, nonce: str, exp: int, fields: dict[str, str]) -> str:
    message = json.dumps([fac.base, nonce, exp, fields], separators=(",", ":"), sort_keys=True)
    return b64e(hmac.new(fac.key("joule-mcp/consent/v1"), message.encode(),
                          hashlib.sha256).digest())


@router.get(AUTHORIZE_PATH, include_in_schema=False)
async def authorize(request: Request) -> Response:
    fac = facade()
    if fac is None:
        return _not_found()
    req = _parse_authz(fac, list(request.query_params.multi_items()))
    if isinstance(req, Response):
        return req
    nonce = secrets.token_urlsafe(32)
    exp = int(_now()) + FLOW_TTL
    consent_id = secrets.token_hex(8)
    fields = req.fields() | {"consent_id": consent_id}
    fields["consent_proof"] = f"{exp}.{_proof(fac, nonce, exp, fields)}"
    response = HTMLResponse(consent_page(
        fac.origin, fac.base + AUTHORIZE_PATH, req.client.name, req.redirect_uri, fields), headers={
        **PAGE_HEADERS, "Referrer-Policy": "origin"})
    _set_cookie(fac, response, _cookie_names(fac, consent_id)[0], nonce, FLOW_TTL)
    return response


_NOT_APPROVED = ("This approval is not valid in this browser, or has expired. Start the "
                 "sign-in again from your application.")


@router.post(AUTHORIZE_PATH, include_in_schema=False)
async def authorize_decision(request: Request) -> Response:
    """Approve or Deny of the page: same origin, the consent cookie, the
    signed proof over exactly the request the page showed, within its time."""
    fac = facade()
    if fac is None:
        return _not_found()
    form = await _read_form(request)
    if form is None:
        return sign_in_failed()
    action = form.pop("consent_action", None)
    consent_id = form.pop("consent_id", "")
    proof = form.pop("consent_proof", "")
    consent_cookie, state_cookie = _cookie_names(fac, consent_id)
    nonce = _read_nonce(request, consent_cookie) if _CONSENT_ID.fullmatch(consent_id) else None
    match = re.fullmatch(r"(\d{10})\.([A-Za-z0-9_-]{43})", proof)
    now = int(_now())
    exp = int(match.group(1)) if match else 0
    if (request.headers.get("origin") != fac.origin or nonce is None or match is None
            or not now < exp <= now + FLOW_TTL or action not in ("approve", "deny")
            or not hmac.compare_digest(match.group(2), _proof(
                fac, nonce, exp, form | {"consent_id": consent_id}))):
        return sign_in_failed(_NOT_APPROVED, 403)
    req = _parse_authz(fac, list(form.items()))
    if isinstance(req, Response):
        return req
    if action == "deny":
        response: Response = _to_client(fac, req.redirect_uri, {"error": "access_denied"},
                                        req.state, 303)
    else:
        browser_nonce = secrets.token_urlsafe(32)
        state_payload: dict[str, Any] = {
            "c": digest(req.client.client_id), "r": req.redirect_uri,
            "k": consent_id, "b": digest(browser_nonce), "exp": now + FLOW_TTL,
        }
        if req.state is not None:
            state_payload["s"] = req.state
        state = seal(fac.key("joule-mcp/state/v1"), state_payload)
        target = fac.uaa_url + "/oauth/authorize?" + urlencode({
            "response_type": "code", "client_id": fac.client_id,
            "redirect_uri": fac.callback, "state": state,
            "code_challenge": req.code_challenge, "code_challenge_method": "S256",
            "scope": fac.scope,
        })
        response = _redirect(target, 303)
        _set_cookie(fac, response, state_cookie, browser_nonce, FLOW_TTL)
    response.delete_cookie(consent_cookie, path="/", secure=fac.secure, httponly=True,
                           samesite="lax")
    return response


# ---------------------------------------------------------------------------
# Callback from XSUAA
# ---------------------------------------------------------------------------
@router.get(CALLBACK_PATH, include_in_schema=False)
async def callback(request: Request) -> Response:
    """Verify the state and the browser that approved, then hand the client
    XSUAA's code inside a code envelope. Nothing is fetched here."""
    fac = facade()
    if fac is None:
        return _not_found()
    values, repeated = _single(list(request.query_params.multi_items()))
    payload = open_sealed(fac.key("joule-mcp/state/v1"), values.get("state"), max_len=8192)
    if repeated or payload is None or not _fresh(payload):
        # INFO: anybody can call this route; a WARNING per call would flood.
        logger.info("Joule MCP OAuth: callback with an invalid or expired state")
        return sign_in_failed()
    redirect_uri, client_hash = payload.get("r"), payload.get("c")
    consent_id, browser = payload.get("k"), payload.get("b")
    client_state = payload.get("s")
    if (not isinstance(redirect_uri, str) or not isinstance(client_hash, str)
            or not isinstance(consent_id, str) or not _CONSENT_ID.fullmatch(consent_id)
            or not isinstance(browser, str)
            or (client_state is not None and not isinstance(client_state, str))):
        return sign_in_failed()
    cookie = _cookie_names(fac, consent_id)[1]
    nonce = _read_nonce(request, cookie)
    if nonce is None or not hmac.compare_digest(digest(nonce), browser):
        logger.info("Joule MCP OAuth: callback not in the browser that approved")
        return sign_in_failed("This sign-in was not approved in this browser, or has "
                               "already completed. Start it again from your application.")
    if not allowed_redirect(redirect_uri):
        return sign_in_failed()
    if "error" in values:
        logger.info("Joule MCP OAuth: XSUAA answered the authorization with an error")
        response: Response = _to_client(fac, redirect_uri, {"error": "access_denied"},
                                        client_state)
    elif not values.get("code"):
        response = _to_client(fac, redirect_uri, {"error": "server_error"}, client_state)
    else:
        code = seal(fac.key("joule-mcp/code/v1"), {
            "x": values["code"], "c": client_hash, "r": digest(redirect_uri),
            "exp": int(_now()) + CODE_TTL,
        }, "jmcode.")
        response = _to_client(fac, redirect_uri, {"code": code}, client_state)
    response.delete_cookie(cookie, path="/", secure=fac.secure, httponly=True, samesite="lax")
    return response


# ---------------------------------------------------------------------------
# Token endpoint
# ---------------------------------------------------------------------------
async def _xsuaa_token(fac: Facade, step: str, data: dict[str, str]) -> dict[str, Any] | None:
    """One call of XSUAA's token endpoint with our client credentials; the
    JSON object of a 200, else ``None``. The body of an error status is never
    read; no redirect is followed; the log names the step and the status or
    exception class only."""
    install_request_log_filter()
    quiet = request_log_quiet.set(True)
    try:
        async with httpx.AsyncClient(timeout=UAA_TIMEOUT, follow_redirects=False,
                                     transport=_transport) as client:
            async with client.stream("POST", fac.uaa_url + "/oauth/token", data=data,
                                     auth=(fac.client_id, fac.client_secret),
                                     headers={"Accept": "application/json"}) as resp:
                if resp.status_code != 200:
                    logger.warning("Joule MCP OAuth: %s at XSUAA answered %d", step,
                                   resp.status_code)
                    return None
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_UAA_ANSWER:
                        logger.warning("Joule MCP OAuth: %s at XSUAA answered too much", step)
                        return None
    except (httpx.HTTPError, OSError) as exc:
        logger.warning("Joule MCP OAuth: %s at XSUAA failed (%s)", step, type(exc).__name__)
        return None
    finally:
        request_log_quiet.reset(quiet)
    try:
        answer = json.loads(body)
    except (ValueError, RecursionError):
        answer = None
    if not isinstance(answer, dict) or not _str(answer.get("access_token")):
        logger.warning("Joule MCP OAuth: %s at XSUAA gave no access token", step)
        return None
    return answer


WIDENED = "The token carries more than this server may hand out."


async def _checked_claims(fac: Facade,
                          access_token: str) -> tuple[dict[str, Any] | None, str]:
    """The claims of a token this facade may hand out, else ``(None,
    description)``: valid for this app, the ``joule`` scope, a user, and NO
    other scope of this app. The narrowed ``scope`` sent to XSUAA is only a
    request; if XSUAA ignored or widened it, an admin's full token would reach
    the MCP client, so the token itself is checked (on both grants). Scopes of
    other applications (``openid``, ``uaa.user``) are not this app's."""
    validator = auth.get_validator()
    if validator is None:
        return None, "The token could not be checked."
    try:
        claims = await asyncio.to_thread(validator.validate, access_token)
    except HTTPException:
        logger.warning("Joule MCP OAuth: XSUAA's token did not validate")
        return None, "The token could not be checked."
    if not validator.has_scope(claims, "joule"):
        logger.info("Joule MCP OAuth: token without the joule scope refused")
        return None, LACKS_ROLE
    if not auth.is_user_token(claims):
        logger.warning("Joule MCP OAuth: token that is not a user token refused")
        return None, "A signed-in user is required."
    own, joule = f"{fac.xsappname}.", f"{fac.xsappname}.joule"
    scopes = claims.get("scope") or []
    if not isinstance(scopes, list) or any(
            not isinstance(s, str) or (s.startswith(own) and s != joule) for s in scopes):
        logger.warning("Joule MCP OAuth: token with scopes of this app beyond joule refused")
        return None, WIDENED
    return claims, ""


def _refresh_key(fac: Facade) -> bytes:
    return fac.key(json.dumps(["joule-mcp/refresh/v1", fac.uaa_url, fac.client_id]))


async def _issue(fac: Facade, client: Client, step: str, data: dict[str, str]) -> Response:
    answer = await _xsuaa_token(fac, step, data)
    if answer is None:
        return _oauth_error("invalid_grant", "The grant was refused.")
    access_token = answer["access_token"]
    claims, description = await _checked_claims(fac, access_token)
    if claims is None:
        return _oauth_error("invalid_grant", description)
    expires_in = answer.get("expires_in")
    if not isinstance(expires_in, int) or isinstance(expires_in, bool) or expires_in <= 0:
        exp = claims.get("exp")
        expires_in = max(0, exp - int(_now())) if isinstance(exp, int) else 0
    granted = [s for s in (f"{fac.xsappname}.joule", "openid")
               if s in (claims.get("scope") or [])]
    out: dict[str, Any] = {"access_token": access_token, "token_type": "Bearer",
                           "expires_in": expires_in, "scope": " ".join(granted)}
    refresh = _str(answer.get("refresh_token"))
    if refresh and len(refresh) <= MAX_ENVELOPE // 2:
        out["refresh_token"] = seal(_refresh_key(fac), {
            "t": refresh, "c": digest(client.client_id)}, "jmrt.")
    return JSONResponse(out, headers=dict(_NO_STORE))


@router.post(TOKEN_PATH, include_in_schema=False)
async def token(request: Request) -> Response:
    fac = facade()
    if fac is None:
        return _not_found()
    form = await _read_form(request)
    if form is None:
        return _oauth_error("invalid_request", "The request is not a valid token request.")
    grant_type = form.get("grant_type")
    if grant_type not in _GRANT_TYPES:
        if grant_type is None:
            return _oauth_error("invalid_request", "grant_type is required.")
        return _oauth_error("unsupported_grant_type", "This grant type is not supported.")
    client = lookup_client(fac, form.get("client_id"))
    if client is None:
        return _oauth_error("invalid_client", "The client is not known.", 401)
    if grant_type == "authorization_code":
        verifier = form.get("code_verifier") or ""
        if not _VERIFIER.fullmatch(verifier):
            return _oauth_error("invalid_request", "A valid code_verifier is required.")
        payload = open_sealed(fac.key("joule-mcp/code/v1"), form.get("code"), "jmcode.")
        redirect_uri = form.get("redirect_uri")
        if (payload is None or not _fresh(payload) or not isinstance(payload.get("x"), str)
                or not isinstance(redirect_uri, str)
                or not hmac.compare_digest(str(payload.get("c")), digest(client.client_id))
                or not hmac.compare_digest(str(payload.get("r")), digest(redirect_uri))
                or redirect_uri not in client.redirect_uris):
            return _oauth_error("invalid_grant", "The authorization code is not valid.")
        return await _issue(fac, client, "code exchange", {
            "grant_type": "authorization_code", "code": payload["x"],
            "redirect_uri": fac.callback, "code_verifier": verifier,
        })
    payload = open_sealed(_refresh_key(fac), form.get("refresh_token"), "jmrt.")
    if form.get("refresh_token") is None:
        return _oauth_error("invalid_request", "refresh_token is required.")
    if (payload is None or not isinstance(payload.get("t"), str)
            or not hmac.compare_digest(str(payload.get("c")), digest(client.client_id))):
        return _oauth_error("invalid_grant", "The refresh token is not valid.")
    return await _issue(fac, client, "refresh", {
        "grant_type": "refresh_token", "refresh_token": payload["t"]})


def install(app: FastAPI) -> None:
    """Add the facade's routes; call it before the chat app's catch-all."""
    app.include_router(router)
