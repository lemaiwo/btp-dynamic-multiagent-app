"""What the previews of a run keep of a connector's content tools: standard
library only and outside the web chat package, like
``agents/memory_activity.py``, so the registry and ``agents/run_activity.py``
read it without importing the web chat or a connector type.

A connector type declares, per tool whose results hold the user's content
(mail, calendar entries), one :class:`ToolActivity`: the raw tool name (without
the entry's slug), a ``summary`` that turns the tool's return into a fixed line
of counts and words (never a subject, a sender or a body), and ``ids`` that
picks the ids a later turn may read the item again by. ``types.py`` registers
the declarations of every type at import (:func:`register`).

Decided by the tool's name alone: a connector tool is named
``<slug>_<tool>`` (``agents/connectors/turn.py`` prefixes it), so a name whose
end is a registered tool and whose head has the form of a slug gets the fixed
lines (:func:`activity_summary`, :func:`preview_args`). Another server's tool
of such a name gets them too: the safe direction, as for the memory tools.

* :func:`activity_summary`, hooked into ``registry._short_tool_output``:
  ``error: <code>`` (a code of :data:`ERROR_CODES` or the type's, else
  ``error: provider_error``), ``<tool>: awaiting confirmation``, the type's
  line, or ``<tool>: no result``;
* :func:`preview_args`, hooked into ``run_activity.redact_args``: each of the
  tool's ``dropped_args`` (default ``body``, ``comment``, ``query``) as
  ``"<n chars>"``, every other key as sent.

The stored history (``turn.ConnectorTurn.stored``) uses the same declarations
through the turn's own map of the tools it attached.

**Declared for one turn** (:class:`TurnActivities`): a type whose tool names
are known only per entry and turn (an MCP server's) does not register them for
the process. It declares them through its ``TurnContext.declare`` by their full
(prefixed) name into the turn's own table, which ``turn.ConnectorTurn.run``
binds for the run with :func:`scoped` (a context variable, set and reset in the
run's task; the tasks the run starts copy it). The two hooks consult that table
first, then the fixed names; a name another turn declared, or one declared
after its turn ended, is no connector tool here, so an admin agent's tool of
such a name keeps its own preview. The stored history does not read these
declarations.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

SLUG_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")
DROPPED_ARGS = ("body", "comment", "query")
# The codes every connector tool may answer (the turn's and the confirmation
# mechanism's); a type adds its own in ``ToolActivity.error_codes``.
ERROR_CODES = frozenset({
    "sign_in_required", "forbidden", "invalid_argument", "recipient_not_allowed",
    "confirmation_limit", "provider_error", "not_found", "throttled", "sign_in_unavailable",
})
# What the stored history keeps as the message of a declared tool's refusal
# (:func:`stored_error`): fixed texts by code, whatever the type answered.
ERROR_MESSAGES = {
    "sign_in_required": ("This connector needs the user to sign in again. Nothing was done. "
                         "Tell the user to sign in with the button shown in the chat, then "
                         "ask again."),
    "sign_in_unavailable": ("This tool needs a sign-in that this connector cannot offer. "
                            "Nothing was done. Tell the user to ask an administrator."),
    "forbidden": "The account may not do this. Nothing was done.",
    "invalid_argument": "The tool refused an argument. Nothing was done.",
    "recipient_not_allowed": "A recipient is not allowed for this connector. Nothing was sent.",
    "confirmation_limit": "Too many requests wait for a confirmation. Nothing was done.",
    "provider_error": "The service answered with an error.",
    "not_found": "The item was not found.",
    "throttled": "The service is busy. Try again later.",
    # Teams and SharePoint (2.67.0); the contracts answer the same texts
    # (teams_contract, files_contract read them from here).
    "team_not_allowed": "This team is not available through this connector.",
    "site_not_allowed": "This site is not available through this connector.",
    "unsupported_type": "This file type cannot be read here.",
    "file_too_large": "The file is larger than this connector handles.",
    "not_a_file": "This is not a file.",
    "not_a_folder": "This is not a folder.",
    "document_budget": "This run has read as many documents as one run may.",
    "name_taken": "Not uploaded: a file of this name is already in the folder.",
    "file_unavailable": "Not uploaded: the file is no longer in this conversation.",
}
GENERIC_ERROR_MESSAGE = "The tool answered with an error."
AWAITING = "awaiting_confirmation"
LINE_MAX = 200
# "!" for SharePoint drive ids (b!...), kept in compound file ids.
ID_RE = re.compile(r"[A-Za-z0-9._~=+/:@!-]{1,512}")
MAX_IDS = 200
MAX_TURN_NAMES = 1000
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def _no_ids(_content: Any) -> list[str]:
    return []


@dataclass(frozen=True)
class ToolActivity:
    """One content tool of a connector type (see the module)."""

    tool: str
    summary: Callable[[Any], str]
    ids: Callable[[Any], list[Any]] = _no_ids
    # False: the stored history keeps of a return only the line and the ids.
    keep_return: bool = False
    dropped_args: tuple[str, ...] = DROPPED_ARGS
    error_codes: frozenset[str] = field(default_factory=frozenset)


class _EveryArg(tuple):
    """``dropped_args`` that holds every argument name."""

    def __contains__(self, _key: object) -> bool:
        return True


# ``dropped_args`` for a tool whose arguments are all shown as their length.
EVERY_ARG: tuple[str, ...] = _EveryArg()

_REGISTRY: dict[str, ToolActivity] = {}


class TurnActivities:
    """One turn's own declarations, by full (prefixed) tool name; at most
    :data:`MAX_TURN_NAMES`, the first declaration of a name kept."""

    def __init__(self) -> None:
        self._by_name: dict[str, ToolActivity] = {}

    def declare(self, tool_name: str, activity: ToolActivity) -> None:
        if (tool_name in self._by_name or len(self._by_name) >= MAX_TURN_NAMES
                or not isinstance(tool_name, str) or not _TOOL_NAME_RE.fullmatch(tool_name)):
            return
        self._by_name[tool_name] = activity

    def get(self, tool_name: str) -> ToolActivity | None:
        return self._by_name.get(tool_name)

    def __len__(self) -> int:
        return len(self._by_name)


_TURN: ContextVar[TurnActivities | None] = ContextVar("connector_turn_activities",
                                                     default=None)


@contextmanager
def scoped(declarations: TurnActivities) -> Iterator[TurnActivities]:
    """Bind a turn's declarations for the code (and the tasks it starts)
    inside the block; reset in the same task."""
    token = _TURN.set(declarations)
    try:
        yield declarations
    finally:
        _TURN.reset(token)


def register(*activities: ToolActivity) -> None:
    """Make these tools known to the previews; a second declaration of the
    same tool name replaces the first (two types that share a tool name must
    share its declaration)."""
    for activity in activities:
        _REGISTRY[activity.tool] = activity


def _lookup(tool_name: Any) -> ToolActivity | None:
    if not isinstance(tool_name, str):
        return None
    turn = _TURN.get()
    if turn is not None and (declared := turn.get(tool_name)) is not None:
        return declared
    for index, char in enumerate(tool_name):
        if char != "_" or index == 0:
            continue
        head, tail = tool_name[:index], tool_name[index + 1:]
        if tail in _REGISTRY and SLUG_RE.fullmatch(head):
            return _REGISTRY[tail]
    return None


def is_connector_tool(tool_name: Any) -> bool:
    return _lookup(tool_name) is not None


def is_error(content: Any) -> bool:
    return isinstance(content, dict) and isinstance(content.get("error"), dict)


def summary_line(activity: ToolActivity, content: Any) -> str:
    """The fixed line of ``activity``'s return ``content``; never raises."""
    if is_error(content):
        return f"error: {error_code(activity, content)}"
    if isinstance(content, dict) and content.get("status") == AWAITING:
        return f"{activity.tool}: awaiting confirmation"
    try:
        line = activity.summary(content)
    except Exception:  # noqa: BLE001 - a preview never breaks a run
        line = None
    if isinstance(line, str):
        line = " ".join(line.split())
        if line and len(line) <= LINE_MAX:
            return line
    return f"{activity.tool}: no result"


def error_code(activity: ToolActivity, content: Any) -> str:
    """The code of a refusal ``content``, if it is known (``ERROR_CODES``
    or the type's own), else ``provider_error``."""
    code = content["error"].get("code") if is_error(content) else None
    return code if code in ERROR_CODES | activity.error_codes else "provider_error"


def stored_error(activity: ToolActivity, content: Any) -> dict[str, Any]:
    """A refusal as the stored history keeps it: the code and a fixed
    message, nothing else the type answered."""
    code = error_code(activity, content)
    return {"error": {"code": code, "message": ERROR_MESSAGES.get(code, GENERIC_ERROR_MESSAGE)}}


def ids_of(activity: ToolActivity, content: Any) -> list[str]:
    """The ids ``activity`` picks from ``content``, only in the id form."""
    try:
        found = activity.ids(content)
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(found, list):
        return []
    return [i for i in found if isinstance(i, str) and ID_RE.fullmatch(i)][:MAX_IDS]


def activity_summary(tool_name: Any, content: Any) -> str | None:
    """The fixed preview line of a connector content tool's return; ``None``
    for any other tool."""
    activity = _lookup(tool_name)
    return None if activity is None else summary_line(activity, content)


def _length(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return f"<{len(text)} chars>"


def kept_args(activity: ToolActivity, args: Any) -> Any:
    """``args`` without the text of ``activity.dropped_args`` (each shown as
    its length); fails closed: text that is no JSON object, or any other
    shape, is shown as the length of the whole."""
    if args is None:
        return None
    shown = args
    if isinstance(shown, str):
        try:
            shown = json.loads(shown)
        except ValueError:
            return f"<{len(args)} chars>"
    if not isinstance(shown, dict):
        return _length(args)
    return {key: _length(value) if key in activity.dropped_args else value
            for key, value in shown.items()}


def preview_args(tool_name: Any, args: Any) -> Any:
    """What a preview keeps of a connector content tool's arguments; ``args``
    itself for any other tool."""
    activity = _lookup(tool_name)
    return args if activity is None else kept_args(activity, args)


__all__ = [
    "AWAITING", "DROPPED_ARGS", "ERROR_CODES", "ERROR_MESSAGES", "EVERY_ARG",
    "GENERIC_ERROR_MESSAGE", "MAX_TURN_NAMES", "ToolActivity", "TurnActivities",
    "activity_summary", "error_code", "ids_of", "is_connector_tool", "is_error", "kept_args",
    "preview_args", "register", "scoped", "stored_error", "summary_line",
]
