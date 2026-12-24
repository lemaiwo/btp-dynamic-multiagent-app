"""The ``mcp`` connector type: a generic remote MCP server (design
2026-12-23, "Generic ``mcp`` tools need a card unless listed").

**What the model gets** (:func:`build_toolset`, one turn): the server's tools,
named as the server names them (the turn prefixes them with the entry's slug),
in a session of this turn only, as the turn's user:

* a tool in ``hidden_tools`` does not exist: not listed, not callable, never
  proposed (a call by its name answers ``not_found``);
* a tool in ``direct_tools`` runs at once, one ``tools/call``;
* every other tool only PROPOSES: its call stores the tool's name and the
  arguments the model sent as a confirmation (action ``run_tool``,
  ``confirmations.propose``) and answers ``awaiting_confirmation``; nothing
  reaches the server until the user clicks the card (:func:`execute`).

**Identity** (:func:`_server`). ``jwt``: the user's own JWT of this turn (or
of the deciding request), and without one the entry is refused, never an
application identity (``agents.shared.create_mcp_server``'s local browser
sign-in is not used). ``oauth2``: ``PerUserOAuth2Auth`` under the entry's
sign-in key (its normalized URL, so DCR and the token row are the same as an
admin agent's server on that URL), the spec from ``oauth2.find_oauth_spec``;
the token is read for ``current_principal``, which is
``signin.token_owner()``, and a user without an owner is refused.
``destination``: ``create_mcp_server``'s destination route; with
``user_context`` the user's JWT must be bound (else refused), without it the
destination's technical user and never the person's token (the kind
``shared``). Every client is the turn's own, closed at its end.

**Text from the server is data.** A tool name the turn could not use safely
(not 1 to 64 of ``A-Za-z0-9_-``, or too long with the slug) is left out;
a description is cut to :data:`DESCRIPTION_MAX` without control or format
characters; a result is text cut at :data:`RESULT_MAX` with a marker; an error
reaches the model and the card only as a fixed text of a closed code
(``provider_error``, ``not_found``, ``invalid_argument``; a sign-in failure
is the turn's ``sign_in_required``), never the server's or the exception's
text (the class goes to the log, never a URL, token or header).

**The card** (:func:`card`, pure): "Run <tool>", a ``Tool`` field and one
field per argument (its name and its value: text, number, boolean, null or a
list of texts and numbers as they are, anything else as compact JSON), each
value at most :data:`VALUE_MAX` characters, all at most :data:`VALUES_MAX`,
at most :data:`MAX_ARGS` names of :data:`ARG_KEY_RE`; arguments that do not
fit are refused before anything is stored (``invalid_argument``).

**The executor** (:func:`execute`) runs the STORED arguments once, in a fresh
session as the deciding user: the tool must be listed by the server now (else
``not_found``) and not be hidden (``recheck``: ``not_allowed``); then one
``tools/call``. Nothing reached the server (no sign-in, unreachable, the
listing failed) or the server refused (a JSON-RPC error, a 401): a failure
code; the tool ran and reported an error (isError): ``tool_error``. Anything
else after the call was sent (a timeout, a lost connection): ``outcome_unknown``, never repeated.

**Previews** (the tool card and the run activity): a connector's tool names
are the server's, so they are registered with
``agents.connectors.activity`` when listed (:func:`_register_previews`): the
line is ``<tool>: <n> arguments`` (no result text) and every argument shows
as its length. A name another type declared is never replaced; at most
:data:`MAX_PREVIEW_NAMES` names per process.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
from mcp.shared.exceptions import McpError
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import BinaryContent
from pydantic_ai.toolsets import WrapperToolset

from agents import shared
from agents.auth import current_jwt
from agents.connectors import activity as ca
from agents.connectors import confirmations as cf
from agents.connectors import signin
from agents.connectors.turn import needs_sign_in
from agents.connectors.types import MCP_RUN_ACTION, TYPES
from agents.destination_auth import DestinationUserRequired
from agents.oauth2 import OAuthAuthorizationRequired, PerUserOAuth2Auth, find_oauth_spec
from agents.shared import PerRunMCPServer, mcp_endpoint_url

logger = logging.getLogger(__name__)

# A tool name the model may call: what every model provider accepts.
TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
NAME_MAX = 64
ARG_KEY_RE = re.compile(r"[A-Za-z0-9_.$@-]{1,64}")
MAX_ARGS = 50
VALUE_MAX = 2000
VALUES_MAX = 20000
RESULT_MAX = 4000
CUT_MARK = " …[cut]"
DESCRIPTION_MAX = 1024
MAX_PREVIEW_NAMES = 1000
TIMEOUT_SECONDS = 30.0
_REMOVED = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})

CONFIRM_NOTE = ("Needs the user's confirmation: a call shows the user a card with these "
                "arguments, and the tool runs only when they confirm. ")


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


TOOL_FAILED = _error(
    "provider_error",
    "The tool reported an error. Its text is not shown here. Tell the user the call failed.")
CALL_FAILED = _error(
    "provider_error",
    "The connector could not complete the call. It may or may not have taken effect: tell "
    "the user, and do not repeat it without asking.")
UNKNOWN_TOOL = _error("not_found", "This connector offers no tool of this name.")
ARGS_DO_NOT_FIT = _error(
    "invalid_argument",
    f"The arguments cannot be shown on a confirmation card: at most {MAX_ARGS} argument "
    "names of letters, digits and _ . $ @ -, each value at most 2,000 characters and "
    "20,000 in all. Nothing was prepared.")


class NoUserToken(Exception):
    """The entry acts as the signed-in user and no user token is bound."""


class NoSignInSpec(Exception):
    """An ``oauth2`` entry whose sign-in key has no spec (no longer offered)."""


# ---------------------------------------------------------------------------
# Names, descriptions, results
# ---------------------------------------------------------------------------
def safe_name(name: Any, room: int = NAME_MAX) -> bool:
    """Whether a server's tool name may be offered: the safe form, and with
    the prefix it gets at most ``room`` characters."""
    return isinstance(name, str) and len(name) <= room and TOOL_NAME_RE.fullmatch(name) is not None


def _plain(text: str, keep_lines: bool = True) -> str:
    return "".join(ch for ch in text
                   if (keep_lines and ch in "\n\t") or unicodedata.category(ch) not in _REMOVED)


def _description(text: Any, *, confirm: bool) -> str:
    kept = _plain(text)[:DESCRIPTION_MAX] if isinstance(text, str) else ""
    return (CONFIRM_NOTE + kept) if confirm else kept


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, BinaryContent):
        return f"[binary content not shown: {len(value.data)} bytes]"
    if isinstance(value, list):
        value = [_as_text(v) if isinstance(v, BinaryContent) else v for v in value]
    try:
        return json.dumps(value, ensure_ascii=False, default=lambda _v: "[not shown]")
    except (TypeError, ValueError):
        return "[result not shown]"


def result_text(result: Any) -> tuple[str, bool]:
    """A tool result as text without control or format characters (line
    feeds and tabs kept), cut at :data:`RESULT_MAX`; and whether it was cut."""
    text = _plain(_as_text(result))
    if len(text) <= RESULT_MAX:
        return text, False
    return text[:RESULT_MAX] + CUT_MARK, True


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------
def _shown_value(value: Any) -> tuple[Any, int]:
    """A card field value and its size in characters; ``ValueError`` for a
    value that is no JSON."""
    if value is None or isinstance(value, (bool, str, int)):
        shown = value
    elif isinstance(value, float) and math.isfinite(value):
        shown = value
    elif isinstance(value, list) and all(
            isinstance(v, (str, int)) and not isinstance(v, bool) for v in value):
        shown = list(value)
    else:
        shown = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                           separators=(",", ":"))
    size = len(shown) if isinstance(shown, str) else len(
        json.dumps(shown, ensure_ascii=False))
    return shown, size


def card_fields(arguments: Any) -> list[dict[str, Any]]:
    """One field per argument; ``ValueError`` when they do not fit a card."""
    if not isinstance(arguments, dict) or len(arguments) > MAX_ARGS:
        raise ValueError("arguments")
    fields: list[dict[str, Any]] = []
    total = 0
    for key, value in arguments.items():
        if not isinstance(key, str) or ARG_KEY_RE.fullmatch(key) is None:
            raise ValueError("argument name")
        shown, size = _shown_value(value)
        if size > VALUE_MAX:
            raise ValueError("value size")
        total += size
        fields.append({"label": key, "value": shown})
    if total > VALUES_MAX:
        raise ValueError("size")
    return fields


def _stored(args: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(args, dict) or set(args) != {"tool", "arguments"}:
        raise ValueError("args")
    tool = args["tool"]
    if not safe_name(tool):
        raise ValueError("tool")
    card_fields(args["arguments"])
    return tool, args["arguments"]


def card(action: str, args: dict[str, Any]) -> dict[str, Any]:
    """Title, fields and body of a stored ``run_tool`` request (pure);
    ``ValueError`` when the request is not one (it is then never stored and
    never confirmed)."""
    if action != MCP_RUN_ACTION:
        raise ValueError("action")
    tool, arguments = _stored(args)
    return {"title": f"Run {tool}",
            "fields": [{"label": "Tool", "value": tool}, *card_fields(arguments)],
            "body": ""}


def recheck(action: str, args: dict[str, Any], config: dict[str, Any]) -> str | None:
    """``not_allowed`` for anything but a ``run_tool`` of a tool of the safe
    form that the entry does not hide now; None when it may go."""
    if action != MCP_RUN_ACTION or not isinstance(args, dict):
        return "not_allowed"
    tool = args.get("tool")
    if not safe_name(tool) or tool in (config.get("hidden_tools") or ()):
        return "not_allowed"
    return None


# ---------------------------------------------------------------------------
# The previews
# ---------------------------------------------------------------------------
class _EveryKey(tuple):
    """``dropped_args`` that holds every argument name: a preview shows each
    argument as its length, never its value."""

    def __contains__(self, _key: object) -> bool:
        return True


def _preview_line(content: Any) -> str | None:
    if isinstance(content, dict) and isinstance(content.get("mcp_tool"), str) \
            and type(content.get("arguments")) is int:
        count = content["arguments"]
        return f"{content['mcp_tool']}: {count} argument{'' if count == 1 else 's'}"
    return None


_MINE: set[str] = set()


def _register_previews(names: list[str]) -> None:
    """Make ``names`` known to the previews (see the module); a name another
    type declared keeps its declaration."""
    fresh = []
    for name in names:
        if name in _MINE or name in ca._REGISTRY:  # the package's registry
            continue
        if len(_MINE) >= MAX_PREVIEW_NAMES:
            break
        _MINE.add(name)
        fresh.append(ca.ToolActivity(name, summary=_preview_line, keep_return=True,
                                     dropped_args=_EveryKey()))
    ca.register(*fresh)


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
    skipped: list[int] = field(default_factory=lambda: [0])

    async def get_tools(self, ctx: Any) -> dict[str, Any]:
        tools = await self.wrapped.get_tools(ctx)
        room = NAME_MAX - len(self.slug) - 1
        out: dict[str, Any] = {}
        skipped = 0
        for name, tool in tools.items():
            if name in self.hidden:
                continue
            if not safe_name(name, room):
                skipped += 1
                continue
            tool_def = replace(tool.tool_def, metadata=None, description=_description(
                tool.tool_def.description, confirm=name not in self.direct))
            out[name] = replace(tool, toolset=self, tool_def=tool_def, max_retries=1)
        if skipped and skipped != self.skipped[0]:
            self.skipped[0] = skipped
            logger.info("connectors: connector '%s' left out %d tool(s) whose names it "
                        "cannot offer", self.slug, skipped)
        _register_previews(list(out))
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
            result = await self.wrapped.direct_call_tool(name, tool_args)
        except asyncio.CancelledError:
            raise
        except ModelRetry:
            logger.info("connectors: a tool of connector '%s' reported an error", self.slug)
            return TOOL_FAILED
        except Exception as exc:
            if needs_sign_in(exc):
                raise  # the turn answers sign_in_required and shows the button
            logger.warning("connectors: a tool call of connector '%s' failed (%s)", self.slug,
                           type(exc).__name__)
            return CALL_FAILED
        text, cut = result_text(result)
        answer: dict[str, Any] = {"mcp_tool": name, "arguments": len(tool_args),
                                  "result": text}
        if cut:
            answer["truncated"] = True
        return answer


async def build_toolset(ctx: Any) -> McpToolset:
    """The entry's toolset for one turn (``agents.connectors.turn.TurnContext``);
    raises when the entry cannot act as this user (the turn leaves it out)."""
    config = ctx.config
    server = await _server(config, sign_in_key=ctx.sign_in_key, owner=ctx.owner,
                           jwt=current_jwt.get())
    ctx.on_close(server.http_client.aclose)
    return McpToolset(server, slug=ctx.slug, connector_id=ctx.connector_id,
                      direct=frozenset(config.get("direct_tools") or ()),
                      hidden=frozenset(config.get("hidden_tools") or ()),
                      propose=ctx.propose)


# ---------------------------------------------------------------------------
# The executor
# ---------------------------------------------------------------------------
async def _close(server: PerRunMCPServer, entered: bool) -> None:
    try:
        if entered:
            await server.__aexit__(None, None, None)
    except Exception as exc:  # noqa: BLE001 - the outcome is already known
        logger.warning("connectors: closing an MCP session failed (%s)", type(exc).__name__)
    try:
        await server.http_client.aclose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("connectors: closing an MCP client failed (%s)", type(exc).__name__)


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
        tool, arguments = _stored(args)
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
            result = await server.direct_call_tool(tool, arguments)
        except asyncio.CancelledError:
            raise
        except ModelRetry as exc:
            # The server answered. pydantic-ai raises ModelRetry for a JSON-RPC
            # error (inside its ``except McpError``: the call was refused, the
            # tool did not run) and for a result with isError (the tool ran).
            if isinstance(exc.__context__, McpError):
                return {"outcome": "provider_error"}
            return {"outcome": "tool_error"}
        except Exception as exc:  # noqa: BLE001
            if _needs_user(exc):
                return {"outcome": "sign_in_required"}  # refused (401), not run
            logger.warning("connector confirmation %s: the tool call raised %s; outcome "
                           "unknown", context.confirmation_id, type(exc).__name__)
            return {"outcome": cf.UNKNOWN_OUTCOME}
        return {"outcome": "done", "result": result_text(result)[0]}
    finally:
        await _close(server, entered)


__all__ = [
    "ARGS_DO_NOT_FIT", "CALL_FAILED", "McpToolset", "NoSignInSpec", "NoUserToken",
    "TOOL_FAILED", "UNKNOWN_TOOL", "build_toolset", "card", "card_fields", "execute",
    "recheck", "result_text", "safe_name",
]
