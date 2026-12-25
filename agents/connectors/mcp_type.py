"""The ``mcp`` connector type: a generic remote MCP server (design
2026-12-23, "Generic ``mcp`` tools need a card unless listed"). The server's
text (names, schemas, results, the card) is ``agents.connectors.mcp_text``.

**What the model gets** (:func:`build_toolset`, one turn): the server's tools,
named as the server names them (the turn prefixes them with the entry's slug),
in a session of this turn only, as the turn's user:

* a tool in ``hidden_tools`` does not exist: not listed, not callable, never
  proposed (a call by its name answers ``not_found``); hidden wins over
  ``direct_tools``;
* a tool in ``direct_tools`` runs at once, one ``tools/call``;
* every other tool only PROPOSES: its call stores the tool's name and the
  arguments the model sent as a confirmation (action ``run_tool``,
  ``confirmations.propose``) and answers ``awaiting_confirmation``; nothing
  reaches the server until the user clicks the card (:func:`execute`).

A tool whose name or schema the turn cannot offer safely is left out (one
INFO line with the count). Each offered tool is declared for the turn's
previews (``TurnContext.declare``: ``<tool>: <n> arguments``, every argument
shown as its length; nothing is written to the process-wide registry).

**Identity** (:func:`_server`). ``jwt``: the user's own JWT of this turn (or
of the deciding request); without one the entry is refused ("not available"),
never an application identity (``agents.shared.create_mcp_server``'s local
browser sign-in is not used). ``oauth2``: ``PerUserOAuth2Auth`` under the
entry's sign-in key (its normalized URL, so DCR and the token row are the same
as an admin agent's server on that URL), the spec from
``oauth2.find_oauth_spec``; the token is read for ``current_principal``, which
is ``signin.token_owner()``. A personal entry without a token owner or a spec
is built as a toolset that raises ``OAuthAuthorizationRequired`` when the
turn enters it, so the turn shows its sign-in button. ``destination``:
``create_mcp_server``'s destination route; with ``user_context`` the user's JWT
must be bound (else refused), without it the destination's technical user and
never the person's token (the kind ``shared``). Every client is the turn's own,
closed at its end.

**One ``tools/call``** (:func:`_call`) goes through the MCP session's own
``call_tool`` with a read timeout of :data:`CALL_TIMEOUT_SECONDS`, never
pydantic-ai's ``direct_call_tool`` (which turns every ``McpError``, the read
timeout included, into ``ModelRetry`` and so hides whether the call left). A
result with ``isError``: the tool ran and reported an error (``tool_error``,
:data:`mcp_text.TOOL_FAILED` for the model). A timeout, a transport error or a
JSON-RPC error after the request was written: the outcome is unknown
(:data:`mcp_text.CALL_FAILED` for the model, ``outcome_unknown`` for a card),
never repeated.

**The executor** (:func:`execute`) runs the STORED arguments once, in a fresh
session as the deciding user (``ExecuteContext.owner`` and ``.sign_in_key``):
refused before anything is sent are a re-check (``not_allowed``: hidden now),
no user (``sign_in_required``), no usable entry (``connector_unavailable``),
a failed connect or listing (``sign_in_required`` when the auth refused, else
``provider_error``) and a tool the server no longer lists (``not_found``).
After that, one call: ``done`` with the cut result text, ``tool_error``, or
``outcome_unknown``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import httpx
from mcp import types as mcp_types
from pydantic_ai.toolsets import AbstractToolset, WrapperToolset

from agents import shared
from agents.auth import current_jwt
from agents.connectors import confirmations as cf
from agents.connectors import mcp_text as mx
from agents.connectors import signin
from agents.connectors.mcp_text import (  # noqa: F401 - re-exported
    ARGS_DO_NOT_FIT,
    CALL_FAILED,
    CUT_MARK,
    DESCRIPTION_MAX,
    TOOL_FAILED,
    UNKNOWN_TOOL,
    card,
    card_fields,
    recheck,
    result_text,
    safe_name,
)
from agents.connectors.turn import needs_sign_in
from agents.connectors.types import MCP_RUN_ACTION, TYPES
from agents.destination_auth import DestinationUserRequired
from agents.oauth2 import OAuthAuthorizationRequired, PerUserOAuth2Auth, find_oauth_spec
from agents.shared import PerRunMCPServer, mcp_endpoint_url

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30.0
# The read timeout of one tools/call: below the confirmation executor's own
# deadline (``confirmations.EXECUTE_SECONDS``), so our answer is the one used.
CALL_TIMEOUT_SECONDS = 50.0
# How long closing a session may take: the exit runs in the task that entered
# the session (anyio's cancel scopes demand it), bounded so a server that
# never answers the close cannot hold the executor or the turn.
EXIT_SECONDS = 5.0


class NoUserToken(Exception):
    """The entry acts as the signed-in user and no user token is bound."""


class NoSignInSpec(Exception):
    """An ``oauth2`` entry whose sign-in key has no spec (no longer offered)."""


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------
class _BearerAuth(httpx.Auth):
    """The user's own token, captured for one turn or one execution."""

    requires_request_body = False

    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request: httpx.Request):  # type: ignore[override]
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request

    def __repr__(self) -> str:
        return "_BearerAuth()"


def _http_server(url: str, auth: httpx.Auth) -> PerRunMCPServer:
    return PerRunMCPServer(
        url=mcp_endpoint_url(url), max_retries=1,
        http_client=httpx.AsyncClient(auth=auth, follow_redirects=False,
                                      timeout=httpx.Timeout(TIMEOUT_SECONDS)))


async def _server(config: dict[str, Any], *, sign_in_key: str | None, owner: str | None,
                  jwt: str | None) -> PerRunMCPServer:
    """The entry's MCP server as the user ``owner`` / ``jwt`` (see the
    module). Raises :class:`NoUserToken`, :class:`NoSignInSpec` or
    ``OAuthAuthorizationRequired`` before anything is sent."""
    mode = config.get("auth_mode")
    url = str(config.get("url") or "")
    if mode == "destination":
        oauth: dict[str, Any] = {"destination": config.get("destination")}
        if config.get("user_context") is True:
            if not jwt:
                raise NoUserToken()
            oauth["user_context"] = True
        # Read at the call: test suites replace it on the module.
        return shared.create_mcp_server("connector", url, "destination", oauth=oauth,
                                        max_retries=1)
    if mode == "jwt":
        if not jwt:
            raise NoUserToken()
        return _http_server(url, _BearerAuth(jwt))
    if mode == "oauth2":
        if not owner or not sign_in_key:
            raise OAuthAuthorizationRequired(sign_in_key or "", None, reason="no-principal")
        spec = await find_oauth_spec(sign_in_key)
        if spec is None:
            raise NoSignInSpec()
        return _http_server(url, PerUserOAuth2Auth(server_key=sign_in_key, spec_oauth=spec))
    raise ValueError("auth_mode")


def _needs_user(exc: BaseException) -> bool:
    if needs_sign_in(exc) or isinstance(exc, (DestinationUserRequired, NoUserToken)):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_needs_user(e) for e in exc.exceptions)
    return False


async def _call(server: PerRunMCPServer, name: str,
                arguments: dict[str, Any]) -> mcp_types.CallToolResult:
    """One ``tools/call`` on the server's own session (see the module); the
    session is entered (again) for the call."""
    async with server:
        return await server._client.call_tool(  # the session pydantic-ai opened
            name, arguments, read_timeout_seconds=timedelta(seconds=CALL_TIMEOUT_SECONDS))


# ---------------------------------------------------------------------------
# The turn's toolset
# ---------------------------------------------------------------------------
@dataclass
class McpToolset(WrapperToolset):
    """One entry's server tools for one turn (see the module); wraps the
    turn's server, whose per-run copy pydantic-ai enters."""

    slug: str = ""
    connector_id: str = ""
    direct: frozenset[str] = frozenset()
    hidden: frozenset[str] = frozenset()
    propose: Any = None  # the turn's cf.ProposeContext
    declare: Any = None  # the turn's TurnContext.declare
    skipped: list[int] = field(default_factory=lambda: [0])

    async def get_tools(self, ctx: Any) -> dict[str, Any]:
        tools = await self.wrapped.get_tools(ctx)
        room = mx.NAME_MAX - len(self.slug) - 1
        out: dict[str, Any] = {}
        skipped = 0
        for name, tool in tools.items():
            if name in self.hidden:
                continue
            schema = mx.clean_schema(tool.tool_def.parameters_json_schema)
            if not safe_name(name, room) or schema is None:
                skipped += 1
                continue
            tool_def = replace(
                tool.tool_def, metadata=None, parameters_json_schema=schema,
                description=mx.description(tool.tool_def.description,
                                           confirm=name not in self.direct))
            out[name] = replace(tool, toolset=self, tool_def=tool_def, max_retries=1)
        if skipped and skipped != self.skipped[0]:
            self.skipped[0] = skipped
            logger.info("connectors: connector '%s' left out %d tool(s) it cannot offer",
                        self.slug, skipped)
        if self.declare is not None:
            self.declare(*(mx.declaration(name, direct=name in self.direct) for name in out))
        return out

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: Any,
                        tool: Any) -> Any:
        if name in self.hidden or not safe_name(name):
            return UNKNOWN_TOOL
        if name not in self.direct:
            try:
                card_fields(tool_args)
            except ValueError:
                return ARGS_DO_NOT_FIT
            return await cf.propose(self.propose, connector_id=self.connector_id,
                                    action=MCP_RUN_ACTION,
                                    args={"tool": name, "arguments": dict(tool_args)})
        try:
            result = await _call(self.wrapped, name, tool_args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if needs_sign_in(exc):
                raise  # the turn answers sign_in_required and shows the button
            logger.warning("connectors: a tool call of connector '%s' failed (%s); outcome "
                           "unknown", self.slug, type(exc).__name__)
            return CALL_FAILED
        if result.isError:
            logger.info("connectors: a tool of connector '%s' reported an error", self.slug)
            return TOOL_FAILED
        text, cut = mx.call_result_text(result)
        answer: dict[str, Any] = {"mcp_tool": name, "arguments": len(tool_args),
                                  "result": text}
        if cut:
            answer["truncated"] = True
        return answer


class _SignInFirst(AbstractToolset):
    """A personal entry that cannot act as this user yet (no token owner, or
    its sign-in is no longer offered): entering it raises
    ``OAuthAuthorizationRequired``, which the turn shows as its sign-in
    button."""

    def __init__(self, sign_in_key: str | None) -> None:
        self._key = sign_in_key or ""

    @property
    def id(self) -> str | None:
        return None

    def _refusal(self) -> OAuthAuthorizationRequired:
        return OAuthAuthorizationRequired(self._key, None, reason="no-token")

    async def __aenter__(self) -> _SignInFirst:
        raise self._refusal()

    async def get_tools(self, ctx: Any) -> dict[str, Any]:
        raise self._refusal()

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: Any,
                        tool: Any) -> Any:
        raise self._refusal()


async def build_toolset(ctx: Any) -> AbstractToolset:
    """The entry's toolset for one turn (``agents.connectors.turn.TurnContext``).
    Raises :class:`NoUserToken` for an entry that needs the user's JWT and has
    none (the turn names it "not available")."""
    config = ctx.config
    try:
        server = await _server(config, sign_in_key=ctx.sign_in_key, owner=ctx.owner,
                               jwt=current_jwt.get())
    except (OAuthAuthorizationRequired, NoSignInSpec):
        return _SignInFirst(ctx.sign_in_key)
    ctx.on_close(server.http_client.aclose)
    return McpToolset(server, slug=ctx.slug, connector_id=ctx.connector_id,
                      direct=frozenset(config.get("direct_tools") or ()),
                      hidden=frozenset(config.get("hidden_tools") or ()),
                      propose=ctx.propose, declare=getattr(ctx, "declare", None))


# ---------------------------------------------------------------------------
# The executor
# ---------------------------------------------------------------------------
async def _close(server: PerRunMCPServer, entered: bool) -> None:
    try:
        if entered:
            async with asyncio.timeout(EXIT_SECONDS):
                await server.__aexit__(None, None, None)
    except Exception as exc:  # noqa: BLE001 - the outcome is already known
        logger.warning("connectors: closing an MCP session failed (%s)", type(exc).__name__)
    finally:
        # Also when a cancel arrives while the session closes: the client is
        # closed in a task of its own that the cancel cannot reach.
        try:
            await asyncio.shield(server.http_client.aclose())
        except Exception as exc:  # noqa: BLE001
            logger.warning("connectors: closing an MCP client failed (%s)",
                           type(exc).__name__)


def _not_sent(exc: BaseException, step: str, confirmation_id: str) -> dict[str, Any]:
    if _needs_user(exc):
        return {"outcome": "sign_in_required"}
    logger.warning("connector confirmation %s: %s failed (%s); nothing was sent",
                   confirmation_id, step, type(exc).__name__)
    return {"outcome": "provider_error"}


async def execute(action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
    """Run one confirmed ``run_tool`` request (``confirmations.ExecuteContext``)
    once, as the deciding user (see the module)."""
    config = context.config
    code = recheck(action, args, config)
    if code:
        return {"outcome": code}
    try:
        tool, arguments = mx.stored(args)
    except ValueError:
        return {"outcome": "not_allowed"}
    try:
        # The deciding request's token key and the entry's sign-in key, as the
        # mechanism read them; PerUserOAuth2Auth reads the token for
        # current_principal, so the two must name the same user.
        owner = context.owner
        if owner is not None and owner != signin.token_owner():
            owner = None
        server = await _server(config,
                               sign_in_key=context.sign_in_key
                               or TYPES["mcp"].sign_in_key(config),
                               owner=owner, jwt=current_jwt.get())
    except Exception as exc:  # noqa: BLE001 - nothing was sent
        if _needs_user(exc):
            return {"outcome": "sign_in_required"}
        logger.warning("connector confirmation %s: the server could not be set up (%s)",
                       context.confirmation_id, type(exc).__name__)
        return {"outcome": "connector_unavailable"}
    entered = False
    try:
        try:
            await server.__aenter__()
            entered = True
            listed = {t.name for t in await server.list_tools()}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return _not_sent(exc, "connecting", context.confirmation_id)
        if tool not in listed:
            return {"outcome": "not_found"}
        try:
            result = await _call(server, tool, arguments)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if needs_sign_in(exc):
                # PerUserOAuth2Auth refused before sending, or the server
                # answered 401 and no refresh helped: the tool did not run.
                return {"outcome": "sign_in_required"}
            logger.warning("connector confirmation %s: the tool call raised %s; outcome "
                           "unknown", context.confirmation_id, type(exc).__name__)
            return {"outcome": cf.UNKNOWN_OUTCOME}
        if result.isError:
            return {"outcome": mx.TOOL_ERROR}
        return {"outcome": "done", "result": mx.call_result_text(result)[0]}
    finally:
        await _close(server, entered)


__all__ = [
    "CALL_TIMEOUT_SECONDS", "McpToolset", "NoSignInSpec", "NoUserToken", "build_toolset",
    "card", "execute", "recheck",
]
