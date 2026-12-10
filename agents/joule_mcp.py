"""The MCP server for Joule Work (web and desktop) at ``/mcp/agents``.

Joule Work adds a customer MCP server as a connector; this one offers the
agents an admin made available to SAP Joule (``expose_joule``), as read from
``registry.build.joule_agents`` on EVERY request, so a registry reload that
switches an agent off removes its tool at once, with nothing to rebuild here.

Tools: ``list_agents()`` (``[{name, slug, description}]``) and one
``ask_<slug>(question, conversation_id?)`` per agent the caller's tier allows
(``agents/access.py``: an advanced agent only for the developer or admin
scope). ``ask_<slug>`` runs that agent as the caller
(``agents/joule_mcp_ask.py``).

**Transport.** Streamable HTTP through the SDK's
``StreamableHTTPSessionManager`` in stateless JSON mode: nothing of a caller
is kept between requests (one app instance or several alike). The manager can
run once per instance, so :func:`running` makes a new one for each run of the
app's lifespan.

**Identity.** ``JWTBindingMiddleware`` (``app.py``) validates the bearer
token; :class:`JouleMcpApp` then applies ``auth.require_joule_user`` (the
``joule`` scope AND a signed-in user, never a client-credentials token): a
mount runs no FastAPI dependency, so the wrapper calls it itself. The SDK
runs the protocol handlers in the session manager's task group, which was
created in the LIFESPAN's context, not the request's: the request's
contextvars (``current_jwt``, ``current_claims``...) are NOT visible inside a
handler. The wrapper therefore hands the validated caller to the handlers in
the ASGI scope (:data:`SCOPE_KEY`), which the SDK passes on as
``request_context.request``; a handler reads it with :func:`_caller` and,
when it runs something as the user (``joule_mcp_ask.ask``), binds and resets
the contextvars itself, in its own task.

**Authorization discovery (RFC 9728).** A 401 carries ``WWW-Authenticate:
Bearer resource_metadata="<public base>/.well-known/oauth-protected-resource
/mcp/agents"``, and that document (served anonymously, :data:`router`) names
this resource and its authorization server: on XSUAA the app's own OAuth
facade (``agents/joule_oauth.py``, the public base), without it the OIDC
issuer (or, locally, the validator's URL); the standard MCP authorization
discovery.

**What leaves.** Refusals are fixed texts: no token, claim or argument value
is echoed to the client or written to the log; tool names a client sends are
never echoed either (an unknown or hidden tool is the fixed
:data:`UNKNOWN_TOOL`).
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.concurrency import run_in_threadpool

from agents import access, auth, joule_mcp_ask

logger = logging.getLogger(__name__)

MOUNT_PATH = "/mcp/agents"
METADATA_PATH = "/.well-known/oauth-protected-resource" + MOUNT_PATH
# The ASGI scope key under which the wrapper hands the caller to the handlers.
SCOPE_KEY = "agents.joule_mcp.caller"

LIST_AGENTS = "list_agents"
ASK_PREFIX = "ask_"
MAX_TOOL_NAME = 64
MAX_DESCRIPTION = 1000

UNKNOWN_TOOL = "Unknown tool."
CALL_FAILED = "The tool call failed."
_UNAUTHORIZED = "Authentication required"
_FORBIDDEN = "Joule scope required"
_UNAVAILABLE = "The MCP server is not available"
# The fixed refusals of agents.auth that may be passed on as they are.
_KNOWN_FORBIDDEN = frozenset({"Joule scope required", "A signed-in user is required"})

_LIST_AGENTS_DESCRIPTION = (
    "List the agents you can ask here: their name, slug and description. "
    "Each one is asked with its own tool, ask_<slug>."
)
_ASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {"type": "string", "description": "What to ask the agent."},
        "conversation_id": {
            "type": "string",
            "description": "The conversation_id of an earlier answer, to go on "
            "with that conversation. Leave it out to start a new one.",
        },
    },
    "required": ["question"],
    "additionalProperties": False,
}
_LIST_SCHEMA: dict[str, Any] = {
    "type": "object", "properties": {}, "additionalProperties": False,
}


@dataclass(frozen=True)
class Caller:
    """The validated caller of one MCP request (see the module docstring)."""

    claims: dict[str, Any]
    principal: str | None
    jwt: str | None
    tier: str


@dataclass(frozen=True)
class Offer:
    """One agent offered on this server."""

    tool: str
    slug: str
    name: str
    description: str


# ---------------------------------------------------------------------------
# What is offered
# ---------------------------------------------------------------------------
_SPACES = re.compile(r"[\s\x00-\x1f\x7f-\x9f  ]+")


def one_line(text: Any, limit: int = MAX_DESCRIPTION) -> str:
    """``text`` as one line (control characters and line breaks as spaces,
    runs of space folded), cut at ``limit`` characters."""
    if not isinstance(text, str):
        return ""
    return _SPACES.sub(" ", text).strip()[:limit]


def tool_name(slug: str) -> str:
    """The tool of an agent: ``ask_`` + its slug with ``-`` as ``_``."""
    return ASK_PREFIX + slug.replace("-", "_")


# Names already warned about, per build: one WARNING per build, not one per
# tools/list.
_warned: tuple[int, set[str]] = (0, set())


def _warn_once(build: Any, key: str, message: str, *args: Any) -> None:
    global _warned
    if _warned[0] != id(build):
        _warned = (id(build), set())
    if key in _warned[1]:
        return
    _warned[1].add(key)
    logger.warning(message, *args)


def offered(build: Any, tier: str) -> list[Offer]:
    """The agents of ``build.joule_agents`` a caller of ``tier`` may ask.

    A slug whose tool name would pass 64 characters is left out, and so are
    BOTH agents when two slugs make one tool name (``a-b`` and ``a_b``):
    neither may answer for the other. An agent without a config row in the
    build is left out (fails closed).
    """
    if build is None:
        return []
    configs = {c.get("name"): c for c in (getattr(build, "configs", None) or [])}
    by_tool: dict[str, list[tuple[str, str]]] = {}
    for slug, name in (getattr(build, "joule_agents", None) or {}).items():
        by_tool.setdefault(tool_name(slug), []).append((slug, name))
    offers: list[Offer] = []
    for tool, agents in by_tool.items():
        if len(agents) > 1:
            _warn_once(
                build, tool,
                "Joule Work MCP: the slugs of agents %s make the same tool name "
                "%s; neither is offered",
                ", ".join(repr(name) for _, name in agents), tool,
            )
            continue
        slug, name = agents[0]
        if len(tool) > MAX_TOOL_NAME:
            _warn_once(
                build, tool,
                "Joule Work MCP: the api_slug of agent %r makes a tool name over "
                "%d characters; it is not offered",
                name, MAX_TOOL_NAME,
            )
            continue
        config = configs.get(name)
        if config is None:
            continue
        if not access.agent_allowed(config.get("tier"), tier):
            continue
        offers.append(Offer(tool, slug, name, one_line(config.get("description"))))
    return offers


def _current_build() -> Any:
    from agents.registry import registry

    return registry.build if registry.loaded else None


# ---------------------------------------------------------------------------
# The MCP server
# ---------------------------------------------------------------------------
server: Server = Server("agents")


def _caller() -> Caller | None:
    """The caller the wrapper put in the ASGI scope of this request."""
    try:
        request = server.request_context.request
    except LookupError:
        return None
    scope = getattr(request, "scope", None)
    caller = scope.get(SCOPE_KEY) if isinstance(scope, dict) else None
    return caller if isinstance(caller, Caller) else None


def _caller_and_offers() -> tuple[Caller | None, Any, list[Offer]]:
    """The caller, the build and what it may ask, read once per request so
    a call runs on the build its offer was taken from."""
    caller = _caller()
    if caller is None:  # never through the wrapper: offer nothing
        return None, None, []
    build = _current_build()
    return caller, build, offered(build, caller.tier)


def _tools(offers: list[Offer]) -> list[types.Tool]:
    tools = [types.Tool(name=LIST_AGENTS, description=_LIST_AGENTS_DESCRIPTION,
                        inputSchema=_LIST_SCHEMA)]
    tools += [
        types.Tool(name=o.tool, description=o.description or f"Ask the agent {o.name}.",
                   inputSchema=_ASK_SCHEMA)
        for o in offers
    ]
    return tools


def _error(text: str) -> types.ServerResult:
    return types.ServerResult(types.CallToolResult(
        content=[types.TextContent(type="text", text=text)], isError=True,
    ))


async def _list_tools(_req: types.ListToolsRequest) -> types.ServerResult:
    try:
        offers = _caller_and_offers()[2]
    except Exception as exc:  # noqa: BLE001 - never an error text to the client
        logger.warning("Joule Work MCP: listing the agents failed (%s)",
                       type(exc).__name__)
        offers = []
    return types.ServerResult(types.ListToolsResult(tools=_tools(offers)))


async def _call_tool(req: types.CallToolRequest) -> types.ServerResult:
    """Registered straight into ``request_handlers`` rather than through the
    SDK's ``call_tool`` decorator: that one answers an exception or a schema
    violation with its text (the input included) and shares one tool cache
    across all callers."""
    try:
        name = req.params.name
        caller, build, offers = _caller_and_offers()
        if name == LIST_AGENTS:
            listing = [{"name": o.name, "slug": o.slug, "description": o.description}
                       for o in offers]
            return types.ServerResult(types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(listing))],
                structuredContent={"agents": listing},
            ))
        offer = next((o for o in offers if o.tool == name), None)
        if offer is None or caller is None:
            return _error(UNKNOWN_TOOL)
        return await joule_mcp_ask.ask(build, offer, caller, req.params.arguments)
    except Exception as exc:  # noqa: BLE001 - never an error text to the client
        logger.warning("Joule Work MCP: a tool call failed (%s)", type(exc).__name__)
        return _error(CALL_FAILED)


server.request_handlers[types.ListToolsRequest] = _list_tools
server.request_handlers[types.CallToolRequest] = _call_tool


def new_session_manager() -> StreamableHTTPSessionManager:
    """Stateless, JSON answers: nothing of a caller is kept between requests."""
    return StreamableHTTPSessionManager(app=server, stateless=True, json_response=True)


_manager: StreamableHTTPSessionManager | None = None


@asynccontextmanager
async def running() -> AsyncIterator[None]:
    """Run a fresh session manager for the length of the app's lifespan."""
    global _manager
    manager = new_session_manager()
    async with manager.run():
        _manager = manager
        try:
            yield
        finally:
            _manager = None


# ---------------------------------------------------------------------------
# HTTP: the wrapper, the challenge and the protected-resource metadata
# ---------------------------------------------------------------------------
def is_mcp_path(path: str) -> bool:
    return path in (MOUNT_PATH, MOUNT_PATH + "/")


def _valid_base(value: Any) -> str | None:
    """``value`` when it is a plain ``http(s)://host[:port][/path]`` URL in
    ASCII without control characters, quotes, userinfo, query or fragment;
    else ``None``. It goes into a quoted header value (encoded latin-1) and
    into the metadata, so anything else is left out, never a 500."""
    if not isinstance(value, str) or not value or not value.isascii():
        return None
    if any(ord(c) < 0x21 or c in '"\\\x7f' for c in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or "@" in parts.netloc or parts.query or parts.fragment):
        return None
    return value.rstrip("/")


def _base_url() -> str | None:
    """The public base the challenge and the metadata name.

    Where tokens are enforced only the configured base
    (``auth.public_base_url()``) counts: ``current_base_url`` may come from
    forwarded Host headers, which the caller controls. Locally that fallback
    stays. Either way the value is checked (:func:`_valid_base`).
    """
    if auth.auth_enforced():
        return _valid_base(auth.public_base_url())
    return _valid_base(auth.public_base_url() or auth.current_base_url.get())


def challenge() -> str:
    """The ``WWW-Authenticate`` value of a 401 (RFC 9728, section 5.1)."""
    base = _base_url()
    if not base:
        return "Bearer"
    return f'Bearer resource_metadata="{base}{METADATA_PATH}"'


async def send_refusal(send: Any, status_code: int, detail: str) -> None:
    """A fixed refusal; a 401 carries the challenge."""
    body = json.dumps({"detail": detail}).encode()
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(body)).encode())]
    if status_code == 401:
        headers.append((b"www-authenticate", challenge().encode("latin-1")))
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def send_unauthorized(send: Any) -> None:
    """The middleware's answer to a bad token on this path."""
    await send_refusal(send, 401, _UNAUTHORIZED)


class JouleMcpApp:
    """The ASGI app at ``/mcp/agents``: auth, then the session manager."""

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            return
        request = Request(scope)
        try:
            # Sync (it may validate the token with a blocking JWKS read when
            # the middleware is not in front); the thread copies the context.
            claims = await run_in_threadpool(auth.require_joule_user, request)
        except HTTPException as exc:
            if exc.status_code == 401:
                await send_refusal(send, 401, _UNAUTHORIZED)
            else:
                detail = exc.detail if exc.detail in _KNOWN_FORBIDDEN else _FORBIDDEN
                await send_refusal(send, 403, detail)
            return
        except auth.AuthConfigurationError:
            await send_refusal(send, 503, _UNAVAILABLE)
            return
        manager = _manager
        if manager is None:
            await send_refusal(send, 503, _UNAVAILABLE)
            return
        tier = access.ADVANCED if access.is_developer(claims) else access.BASIC
        # Principal and JWT are read from THIS wrapper's context: the
        # JWTBindingMiddleware (app.py) bound them for this request from the
        # token require_joule_user just validated. The handlers cannot read
        # them (they run in the lifespan's task group), hence the scope key.
        caller = Caller(
            claims=claims,
            principal=auth.current_principal.get(),
            jwt=auth.current_jwt.get(),
            tier=tier,
        )
        await manager.handle_request({**scope, SCOPE_KEY: caller}, receive, send)


mcp_app = JouleMcpApp()

router = APIRouter()


@router.get(METADATA_PATH, include_in_schema=False)
async def protected_resource_metadata() -> JSONResponse:
    """RFC 9728 metadata of this resource; anonymous (the client reads it
    before it signs in). 404 with a fixed text when no usable public base
    (:func:`_base_url`: where tokens are enforced, only a configured one) or
    no authorization server is known."""
    from agents import joule_oauth  # it imports this module

    base = _base_url()
    if joule_oauth.enabled():
        # The OAuth facade of this app (agents/joule_oauth.py) is the
        # authorization server a client talks to; XSUAA stays behind it.
        issuer = base
    else:
        try:
            validator = auth.get_validator()
        except auth.AuthConfigurationError:
            validator = None
        issuer = getattr(validator, "uaa_url", None) or getattr(validator, "issuer", None)
    if not base or not issuer:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return JSONResponse({
        "resource": base + MOUNT_PATH,
        "authorization_servers": [issuer],
        "bearer_methods_supported": ["header"],
    })


def install(app: FastAPI) -> None:
    """Add the metadata route and the MCP endpoint (with and without the
    trailing slash: a mount would redirect the bare path) to ``app``; call it
    before the chat app's catch-all mount."""
    app.include_router(router)
    app.add_route(MOUNT_PATH, mcp_app, include_in_schema=False)
    app.add_route(MOUNT_PATH + "/", mcp_app, include_in_schema=False)
