"""What the ``mcp`` connector type makes of a server's text: names, tool
definitions, results, the card and its re-check, the fixed error answers and
the preview declarations. Pure functions, no I/O; the session side is
``agents.connectors.mcp_type``.

Text from the server is data: a tool name the turn cannot offer safely is left
out (:func:`safe_name`); every ``description`` and ``title`` string of a tool
definition, at any depth of its parameter schema, loses its control and format
characters and is cut to :data:`DESCRIPTION_MAX`; a schema over
:data:`SCHEMA_MAX` characters (or deeper than :data:`SCHEMA_DEPTH`) leaves its
tool out; a result is text cut at :data:`RESULT_MAX`. Errors reach the model
only as the fixed answers below.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from typing import Any

from mcp import types as mcp_types

from agents.connectors import activity as ca
from agents.connectors.types import MCP_RUN_ACTION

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
SCHEMA_MAX = 8192
SCHEMA_DEPTH = 16
_TEXT_KEYS = ("description", "title")
_REMOVED = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
TOOL_ERROR = "tool_error"

CONFIRM_NOTE = ("Needs the user's confirmation: a call shows the user a card with these "
                "arguments, and the tool runs only when they confirm. ")


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


TOOL_FAILED = _error(
    TOOL_ERROR,
    "The tool ran and reported an error. Its text is not shown here. Tell the user the "
    "call failed.")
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


# ---------------------------------------------------------------------------
# Names and tool definitions
# ---------------------------------------------------------------------------
def safe_name(name: Any, room: int = NAME_MAX) -> bool:
    """Whether a server's tool name may be offered: the safe form, and with
    the prefix it gets at most ``room`` characters."""
    return isinstance(name, str) and len(name) <= room and TOOL_NAME_RE.fullmatch(name) is not None


def plain(text: str) -> str:
    """``text`` without control or format characters (line feeds and tabs kept)."""
    return "".join(ch for ch in text
                   if ch in "\n\t" or unicodedata.category(ch) not in _REMOVED)


def description(text: Any, *, confirm: bool) -> str:
    kept = plain(text)[:DESCRIPTION_MAX] if isinstance(text, str) else ""
    return (CONFIRM_NOTE + kept) if confirm else kept


def _walk(value: Any, depth: int) -> Any:
    """Every string at every depth cleaned by :func:`plain` (a description or
    title also cut to :data:`DESCRIPTION_MAX`): enum, default, const, examples
    and pattern values come from the server as much as a description does. A
    key the rule would change is refused, never rewritten: it may be a
    property name, which the server would no longer recognise."""
    if depth > SCHEMA_DEPTH:
        raise ValueError("depth")
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or plain(key) != key:
                raise ValueError("key")
            if key in _TEXT_KEYS and isinstance(item, str):
                out[key] = plain(item)[:DESCRIPTION_MAX]
            else:
                out[key] = _walk(item, depth + 1)
        return out
    if isinstance(value, list):
        return [_walk(item, depth + 1) for item in value]
    if isinstance(value, str):
        return plain(value)
    return value


def clean_schema(schema: Any) -> dict[str, Any] | None:
    """The parameter schema with every string cleaned (descriptions and titles
    also cut); None when it is no object, too deep, holds a key the cleaning
    would change or is over :data:`SCHEMA_MAX` characters (its tool is then
    left out)."""
    if not isinstance(schema, dict):
        return None
    try:
        cleaned = _walk(schema, 0)
        size = len(json.dumps(cleaned, ensure_ascii=False))
    except (ValueError, TypeError, RecursionError):
        return None
    return cleaned if size <= SCHEMA_MAX else None


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
def _part_text(part: Any) -> str:
    if isinstance(part, mcp_types.TextContent):
        return part.text
    if isinstance(part, mcp_types.EmbeddedResource) and isinstance(
            part.resource, mcp_types.TextResourceContents):
        return part.resource.text
    return "[content not shown]"


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=lambda _v: "[not shown]")
    except (TypeError, ValueError):
        return "[result not shown]"


def call_result_text(result: mcp_types.CallToolResult) -> tuple[str, bool]:
    """The text of a successful ``tools/call`` result: its structured content
    when it has only text parts besides, else its parts; cut by
    :func:`result_text`."""
    structured = result.structuredContent
    if structured is not None and all(
            isinstance(p, mcp_types.TextContent) for p in result.content):
        if isinstance(structured, dict) and set(structured) == {"result"}:
            structured = structured["result"]
        return result_text(structured)
    return result_text("\n".join(_part_text(p) for p in result.content))


def result_text(result: Any) -> tuple[str, bool]:
    """A result as text without control or format characters, cut at
    :data:`RESULT_MAX`; and whether it was cut."""
    text = plain(_as_text(result))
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


def stored(args: Any) -> tuple[str, dict[str, Any]]:
    """``(tool, arguments)`` of a stored request; ``ValueError`` otherwise."""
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
    tool, arguments = stored(args)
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
# The previews (declared for one turn: ``TurnContext.declare``)
# ---------------------------------------------------------------------------
def preview_line(content: Any) -> str | None:
    if isinstance(content, dict) and isinstance(content.get("mcp_tool"), str) \
            and type(content.get("arguments")) is int:
        count = content["arguments"]
        return f"{content['mcp_tool']}: {count} argument{'' if count == 1 else 's'}"
    return None


def declaration(name: str, *, direct: bool) -> ca.ToolActivity:
    """The preview declaration of one offered tool: its line, every argument
    shown as its length; the return kept for a direct (reading) tool only (a
    proposal's return holds no result)."""
    return ca.ToolActivity(name, summary=preview_line, keep_return=direct,
                           dropped_args=ca.EVERY_ARG, error_codes=frozenset({TOOL_ERROR}))
