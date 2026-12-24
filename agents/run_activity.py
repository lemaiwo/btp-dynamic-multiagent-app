"""What an API-triggered agent run is doing, while it is doing it.

A job run used to be a black box until it finished: the row held a status and,
at the end, a report. The admin already re-fetches a live run every few
seconds, so all it lacked was something to show. This module is that
something.

It plugs into the same side-channel the chat uses (:mod:`agents.progress`):
the job runner installs a sink for the run, and every ``report_*`` call a
specialist, a delegated peer or a deep sub-agent already makes lands here as
one entry in the run's activity. ``write_todos`` calls also replace the run's
current plan, so a deep agent's todo list can be shown as it changes.

The activity lives in memory while the run is live (it changes several times
a second; writing each change to Postgres would cost more than the run) and is
written to the run row once, when the run ends, so it stays readable after.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator

from agents.connectors.activity import is_connector_tool
from agents.connectors.activity import preview_args as connector_preview_args
from agents.memory_activity import is_memory_tool
from agents.memory_activity import preview_args as memory_preview_args
from agents.progress import ProgressUpdate, current_progress

# The app-level id of the run being recorded (a ``job_runs`` id), bound by
# :func:`recording` next to the progress sink, so it reaches delegated peers
# and deep sub-agents the same way. ``builtin:odata`` writes it into the audit
# row (``agents/odata/tools.py``), so a run's writes can be found by its id;
# pydantic-ai's own ``RunContext.run_id`` differs per agent run (specialist,
# each peer, each sub-agent). ``None`` outside a recorded run (chat).
current_run_id: ContextVar[str | None] = ContextVar("current_run_id", default=None)

# A long deep run makes a few hundred tool calls; keep the most recent ones.
MAX_EVENTS = 500
_DETAIL_CHARS = 240
_OUTPUT_CHARS = 400


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _detail(args: Any) -> str:
    """A one-line preview of a tool call's arguments."""
    if args is None:
        return ""
    if isinstance(args, dict):
        parts = []
        for key, value in args.items():
            shown = value if isinstance(value, str) else json.dumps(value, default=str)
            parts.append(f"{key}={shown}")
        return _clip(", ".join(parts), _DETAIL_CHARS)
    return _clip(str(args), _DETAIL_CHARS)


# ``builtin:hana``'s run_select and export_result, plain or prefixed (`hana_`,
# `hana_0_`): their ``sql`` is model-written text that can quote values out of
# the database it reads, so the preview keeps its length only.
_SQL_LENGTH_ONLY = re.compile(r"(?:hana_(?:\d+_)?)?(run_select|export_result)")

# ``builtin:sharepoint``'s upload_workbook, plain or prefixed (`sharepoint_`,
# `sharepoint_0_`): its sheets are model-written rows, so the preview keeps the
# file name (when it passes the tool's name rule) and the number of sheets.
_UPLOAD_WORKBOOK = re.compile(r"(?:sharepoint_(?:[0-9]+_)?)?upload_workbook")
# ... and its update_register: the rows are supplier names and review results,
# so the preview keeps their number only.
_UPDATE_REGISTER = re.compile(r"(?:sharepoint_(?:[0-9]+_)?)?update_register")

# What a preview keeps of each, in this order; every other key (a file name the
# model chose, a check filter, a note) is dropped.
_KEPT_KEYS = {
    "run_select": ("system", "sql", "top", "offset"),
    "export_result": ("system", "check", "sql", "top"),
}


def _size(value: Any) -> int:
    """The length of a value as text: a string's own, anything else's JSON."""
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, default=str))


def _is_check_name(value: Any) -> bool:
    # Imported here: the package import registers every HANA check, which
    # this module (imported by every runner) should not pay for up front.
    from agents.hana.checks.base import CHECK_NAME_RE

    return isinstance(value, str) and CHECK_NAME_RE.fullmatch(value) is not None


def _is_system_slug(value: Any) -> bool:
    from agents.hana.config import SYSTEM_NAME_RE

    return isinstance(value, str) and SYSTEM_NAME_RE.fullmatch(value) is not None


def redact_args(tool_name: Any, args: Any) -> Any:
    """The arguments of one tool call as every preview may show them: the
    run activity (:func:`_detail_for`), the web chat's tool card and the
    classic chat's tool card (``agents/chat_app.py``).

    For a HANA ``run_select`` (plain or prefixed) a new object holds only
    ``system``, ``sql`` as ``"<n chars>"``, ``top`` and ``offset``; for an
    ``export_result`` only ``system``, ``check`` (only when it has the form
    of a check name, else dropped), ``sql`` as ``"<n chars>"`` (absent for
    an export of a check) and ``top``: those present, in that order. Every
    other key is dropped, ``filename`` among them (the caller's object is
    not changed). For ``builtin:sharepoint``'s ``upload_workbook`` (plain or
    prefixed) a new object holds only ``name`` (when it passes the tool's name
    rule) and ``sheets`` as a count (:func:`_upload_preview`); for its
    ``update_register`` only ``rows`` as a count (:func:`_register_preview`).
    For the web chat's memory tools only ``scope``, ``note_id`` and the
    lengths of ``title`` and ``content`` (``agents/memory_activity.py``).
    For a connector's mail and calendar tools (``<slug>_<tool>``) the
    ``body``, ``comment`` and ``query`` as their lengths
    (``agents/connectors/activity.py``).
    It fails
    closed: arguments handed over as JSON text are read as such, and any
    shape other than an object whose ``sql`` is a string (or, for
    ``export_result``, absent) is shown as the length of the whole,
    ``"<n chars>"``. Every other tool's arguments are returned as
    they are (the same object).

    Known limit: the web chat also stores pydantic-ai's ``new_messages()`` of
    each turn (``chat_messages.model_json``, the conversation history the next
    turn is given, kept for ``CHAT_RETENTION_DAYS``), which holds the real
    tool-call arguments, SQL included. In a conversation that runs an admin
    agent straight (``agent_ref`` ``admin:<name>``) it also holds every tool
    RETURN of that agent: for ``builtin:hana`` session user names, client
    hosts, statement texts and the rows of ``run_select``. That history is not
    redacted here; it is the model's own context, not a preview."""
    if is_memory_tool(tool_name):
        return memory_preview_args(args)
    if is_connector_tool(tool_name):
        return connector_preview_args(tool_name, args)
    if isinstance(tool_name, str) and _UPLOAD_WORKBOOK.fullmatch(tool_name):
        return _upload_preview(args)
    if isinstance(tool_name, str) and _UPDATE_REGISTER.fullmatch(tool_name):
        return _register_preview(args)
    match = _SQL_LENGTH_ONLY.fullmatch(tool_name) if isinstance(tool_name, str) else None
    if match is None:
        return args
    tool = match.group(1)
    if args is None:
        return None
    shown = args
    if isinstance(shown, str):
        try:
            shown = json.loads(shown)
        except ValueError:
            return f"<{len(args)} chars>"
    if not isinstance(shown, dict):
        return f"<{_size(args)} chars>"
    sql_ok = isinstance(shown.get("sql"), str) or (
        tool == "export_result" and "sql" not in shown)
    if not sql_ok:
        return f"<{_size(args)} chars>"
    kept: dict[str, Any] = {}
    for key in _KEPT_KEYS[tool]:
        if key not in shown:
            continue
        if key == "sql":
            kept[key] = f"<{len(shown[key])} chars>"
        elif key == "check":
            if _is_check_name(shown[key]):
                kept[key] = shown[key]
        elif key == "system":
            if _is_system_slug(shown[key]):
                kept[key] = shown[key]
        elif isinstance(shown[key], int) and not isinstance(shown[key], bool):
            kept[key] = shown[key]  # top, offset: only a real integer
    return kept


def _upload_preview(args: Any) -> Any:
    """What a preview keeps of an ``upload_workbook`` call: ``name`` only when
    it passes the tool's name rule, ``sheets`` as a count (only for a list).
    Fails closed like the HANA rule: text that is not a JSON object, or any
    other shape, is shown as the length of the whole."""
    from agents.sharepoint_upload import name_ok

    if args is None:
        return None
    shown = args
    if isinstance(shown, str):
        try:
            shown = json.loads(shown)
        except ValueError:
            return f"<{len(args)} chars>"
    if not isinstance(shown, dict):
        return f"<{_size(args)} chars>"
    kept: dict[str, Any] = {}
    if name_ok(shown.get("name")):
        kept["name"] = shown["name"]
    if isinstance(shown.get("sheets"), list):
        kept["sheets"] = len(shown["sheets"])
    return kept


def _register_preview(args: Any) -> Any:
    """What a preview keeps of an ``update_register`` call: ``rows`` as a
    count (only for a list), nothing else. Fails closed like the others."""
    if args is None:
        return None
    shown = args
    if isinstance(shown, str):
        try:
            shown = json.loads(shown)
        except ValueError:
            return f"<{len(args)} chars>"
    if not isinstance(shown, dict):
        return f"<{_size(args)} chars>"
    return {"rows": len(shown["rows"])} if isinstance(shown.get("rows"), list) else {}


def _detail_for(tool_name: Any, args: Any) -> str:
    """:func:`_detail` of the arguments :func:`redact_args` lets a preview
    show: the same line, except that a HANA ``run_select`` or
    ``export_result`` call shows ``sql=<n chars>`` (or only the length of the
    whole) instead of its SQL."""
    return _detail(redact_args(tool_name, args))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunActivity:
    """The activity of one run: an ordered event list and the current plan.

    Installed directly as the progress sink. ``interactive = False`` tells the
    registry nobody behind this sink can click a sign-in link, so a run that
    needs one fails fast with the link as its answer, exactly as it did before
    runs recorded anything (see ``agents.progress.is_interactive``).
    """

    interactive = False

    def __call__(self, update: ProgressUpdate) -> None:
        self.record(update)

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.plan: list[dict[str, str]] = []
        self._open: dict[str, dict[str, Any]] = {}  # tool_call_id -> its event
        self._dropped = 0

    def _append(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        if len(self.events) > MAX_EVENTS:
            gone = self.events.pop(0)
            self._open.pop(gone.get("id") or "", None)
            self._dropped += 1

    def record(self, update: ProgressUpdate) -> None:
        if update.kind == "tool_start":
            if update.tool_name == "write_todos" and isinstance(update.args, dict):
                self._set_plan(update.args.get("todos"))
            event = {
                "ts": _now(), "agent": update.agent, "kind": "tool",
                "id": update.tool_call_id, "tool": update.tool_name or "?",
                "detail": _detail_for(update.tool_name, update.args),
                "status": "running", "output": "",
            }
            if update.tool_call_id:
                self._open[update.tool_call_id] = event
            self._append(event)
        elif update.kind == "tool_end":
            event = self._open.pop(update.tool_call_id or "", None)
            if event is not None:
                event["status"] = "ok" if update.ok else "error"
                event["output"] = _clip(update.output or "", _OUTPUT_CHARS)
                event["ended"] = _now()
        elif update.kind in ("note", "message", "delegation_start"):
            if update.text:
                self._append({
                    "ts": _now(), "agent": update.agent, "kind": update.kind,
                    "detail": _clip(update.text, _DETAIL_CHARS * 2),
                })

    def record_attachment(self, name: str, media_type: str, size: int) -> None:
        """One entry per file a run was given: name, media type and size,
        never content. ``name`` must already be cleaned by the caller."""
        self._append({
            "ts": _now(), "agent": None, "kind": "attachment",
            "name": name, "media_type": media_type, "size": int(size),
        })

    def _set_plan(self, todos: Any) -> None:
        if not isinstance(todos, list):
            return
        plan = []
        for item in todos:
            if isinstance(item, dict) and item.get("content"):
                plan.append({
                    "content": _clip(str(item["content"]), _DETAIL_CHARS),
                    "status": str(item.get("status") or "pending"),
                })
        self.plan = plan

    def close_open_calls(self) -> None:
        """Mark calls that never returned (timeout, cancel) as interrupted."""
        for event in self._open.values():
            event["status"] = "error"
            event["output"] = "(interrupted)"
        self._open.clear()

    def to_dict(self) -> dict[str, Any]:
        return {"events": list(self.events), "plan": list(self.plan),
                "dropped": self._dropped}


# run id -> activity, for runs in progress in this process
_live: dict[str, RunActivity] = {}


@contextmanager
def recording(run_id: str) -> Iterator[RunActivity]:
    """Collect the progress reports of everything run inside this block.

    The sink is a contextvar, so it reaches every task the run spawns
    (delegations, sub-agents) and nothing outside it.
    """
    activity = RunActivity()
    _live[run_id] = activity
    token = current_progress.set(activity)
    run_token = current_run_id.set(run_id)
    try:
        yield activity
    finally:
        current_run_id.reset(run_token)
        current_progress.reset(token)
        activity.close_open_calls()
        _live.pop(run_id, None)


def live_activity(run_id: str) -> dict[str, Any] | None:
    """The activity of a run still in progress here, or None."""
    activity = _live.get(run_id)
    return activity.to_dict() if activity is not None else None


def final_activity(run_id: str) -> dict[str, Any] | None:
    """The activity to store on a run that is ending: calls still open are
    closed as interrupted first, so the stored copy never shows one running."""
    activity = _live.get(run_id)
    if activity is None:
        return None
    activity.close_open_calls()
    return activity.to_dict()
