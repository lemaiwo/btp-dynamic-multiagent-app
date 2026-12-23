"""What the previews of a run keep of the four memory tools
(``agents/webchat/memory_tools.py``): standard library only and outside the
web chat package, like ``agents/tool_results.py``, so the registry and
``agents/run_activity.py`` read it without importing the web chat (the
registry must never import it: ``tests/test_webchat_user_agents.py``).

A note is the user's personal data, and the user can delete it on the Memory
page; a preview is stored with the conversation (``parts_json``), so it keeps
none of a note's text:

* :func:`activity_summary`, hooked into ``registry._short_tool_output``: the
  fixed lines ``memory_list: n notes``, ``memory_read: 1 note``,
  ``memory_save: saved``, ``memory_delete: deleted``, ``error: <code>`` (a
  code of :data:`ERROR_CODES`, else ``error: memory_unavailable``), and
  ``<tool>: no result`` for anything else;
* :func:`preview_args`, hooked into ``run_activity.redact_args``: ``scope``
  only as ``agent`` or ``shared``, ``note_id`` only in the id form, ``title``
  and ``content`` as ``"<n chars>"``, every other key dropped.

Decided by the tool's name alone (the memory tools are never prefixed), so
another server's tool of exactly these names gets the same lines; an agent
that has one runs its turns without memory (``memory_tools.run_turn``).
"""

from __future__ import annotations

import json
import re
from typing import Any

TOOL_NAMES = ("memory_list", "memory_read", "memory_save", "memory_delete")
ERROR_CODES = frozenset({"not_found", "invalid_title", "invalid_content", "invalid_scope",
                         "memory_full", "memory_unavailable"})
SCOPES = frozenset({"agent", "shared"})
NOTE_ID_RE = re.compile(r"[0-9a-f-]{1,36}")


def is_memory_tool(name: Any) -> bool:
    return isinstance(name, str) and name in TOOL_NAMES


def is_error(content: Any) -> bool:
    """Whether a memory tool's return is a refusal (``{"error": ...}``)."""
    return isinstance(content, dict) and "error" in content


def activity_summary(tool_name: Any, content: Any) -> str | None:
    """The fixed preview line of a memory tool's return; ``None`` for any
    other tool."""
    if not is_memory_tool(tool_name):
        return None
    if is_error(content):
        error = content["error"]
        code = error.get("code") if isinstance(error, dict) else None
        return f"error: {code if code in ERROR_CODES else 'memory_unavailable'}"
    if isinstance(content, dict):
        if tool_name == "memory_list" and isinstance(content.get("notes"), list):
            count = len(content["notes"])
            return f"memory_list: {count} note{'' if count == 1 else 's'}"
        if tool_name == "memory_read" and "note_id" in content:
            return "memory_read: 1 note"
        if tool_name == "memory_save" and "note_id" in content:
            return "memory_save: saved"
        if tool_name == "memory_delete" and content.get("deleted") is True:
            return "memory_delete: deleted"
    return f"{tool_name}: no result"


def _length(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return f"<{len(text)} chars>"


def preview_args(args: Any) -> Any:
    """What a preview keeps of a memory tool call's arguments (see the
    module). Fails closed: text that is not a JSON object, or any other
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
    kept: dict[str, Any] = {}
    if shown.get("scope") in SCOPES:
        kept["scope"] = shown["scope"]
    note_id = shown.get("note_id")
    if isinstance(note_id, str) and NOTE_ID_RE.fullmatch(note_id):
        kept["note_id"] = note_id
    for key in ("title", "content"):
        if key in shown:
            kept[key] = _length(shown[key])
    return kept
