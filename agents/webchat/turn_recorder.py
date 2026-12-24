"""The recorder of one web chat turn: the assistant message's parts and the
events the stream publishes (split out of ``agents/webchat/run.py``, which
re-exports every name here, so ``run.<name>`` keeps working).

Event mapping (the design's contract): the running agent's text deltas are
``text``; its own tool calls other than ``delegate_*`` are ``tool`` cards, and
a document tool's result also a ``file``; the specialists' tool calls reach
the recorder through the progress side channel (``agents.progress``) and are
``tool`` cards too; notes and delegation phases are ``note``; a sign-in notice
is ``message``. Each delegation is an ``agent`` event and part; once per turn,
before ``done``, a ``usage`` event and part. A memory save or delete is a
``memory`` part; a connector's confirmation card a ``confirm`` part (its id)
and event (the card); a connector that needs a sign-in a ``connector`` part.
Previews go through ``mask_text`` and the fixed lines of the registry.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartDeltaEvent,
    PartStartEvent,
    RetryPromptPart,
    TextPart,
    TextPartDelta,
)

from agents.errors import mask_text
from agents.memory_activity import is_error as memory_error
from agents.memory_activity import is_memory_tool
from agents.progress import ProgressUpdate
from agents.registry import _short_tool_output
from agents.run_activity import _clip, _detail_for
from agents.webchat.docgen import TOOL_NAMES
from agents.webchat.turn_stream import Turn

DELEGATE_PREFIX = "delegate_"
ORCHESTRATOR_AGENT = "orchestrator"
WORKING = "Working…"
COMPOSING = "Composing the answer…"
OUTPUT_CHARS = 400


# ---------------------------------------------------------------------------
# What the run did: parts and events
# ---------------------------------------------------------------------------
def _preview_args(name: Any, args: Any) -> str:
    try:
        return mask_text(_detail_for(name, args))
    except Exception:  # noqa: BLE001 - a preview never breaks a run
        return ""


def _preview_output(text: str | None) -> str:
    return _clip(mask_text(text or ""), OUTPUT_CHARS) if text else ""


def _ms(since: float) -> int:
    return int((time.monotonic() - since) * 1000)


def _count(value: Any) -> int:
    """A token count as an int; anything else is 0 (usage holds numbers only)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _usage_numbers(usage: Any) -> dict[str, int] | None:
    """The numbers of a delegation's ``usage`` dict, ``None`` without one."""
    if not isinstance(usage, dict):
        return None
    out = {k: _count(usage.get(k)) for k in
           ("input_tokens", "output_tokens", "cache_read_tokens", "requests")}
    model = usage.get("model")
    out["model"] = model if isinstance(model, str) else None
    return out


def _docgen_output(content: Any) -> str:
    if isinstance(content, dict):
        if isinstance(content.get("error"), dict):
            return f"error: {content['error'].get('code', 'error')}"
        if content.get("file_id"):
            return f"{content.get('name')} ({content.get('size')} bytes)"
    return ""


class TurnRecorder:
    """Builds the assistant message's parts and publishes the events.

    The progress sink and the event stream handler both run on the event
    loop and mutate this in synchronous bursts only, so no lock is needed.
    """

    def __init__(self, turn: Turn, agent_label: str = ORCHESTRATOR_AGENT) -> None:
        self.turn = turn
        # The name on the running agent's own tool cards.
        self.agent_label = agent_label
        self.parts: list[dict[str, Any]] = []
        self._tools: dict[str, dict[str, Any]] = {}
        self._tool_started: dict[str, float] = {}
        self._agents: dict[str, dict[str, Any]] = {}
        self._agent_started: dict[str, float] = {}
        self._card_ids: dict[str, str] = {}
        self._suppressed: set[str] = set()
        # The files that have a card, so no file is shown twice.
        self._file_ids: set[str] = set()
        self.note = WORKING
        # Whether an own tool's return is a refusal (the turn's connectors).
        self.refused: Any = lambda _name, _content: False
        self.delegations = 0
        self.last_activity = time.monotonic()
        self._noted = False
        self.finished = False

    # -- events --------------------------------------------------------------
    def _touch(self) -> None:
        self.last_activity = time.monotonic()
        self._noted = False

    def text(self, delta: str) -> None:
        if not delta:
            return
        last = self.parts[-1] if self.parts else None
        if last is not None and last["type"] == "text":
            last["text"] += delta
        else:
            self.parts.append({"type": "text", "text": delta})
        self.turn.publish("text", {"delta": delta})
        self._touch()

    def tool_start(self, card_id: str, agent: str, name: str, args: Any,
                   agent_id: str | None = None) -> None:
        part = {"type": "tool", "id": card_id, "agent": agent, "agent_id": agent_id,
                "name": name, "status": "running", "args": _preview_args(name, args),
                "output": "", "duration_ms": None}
        self.parts.append(part)
        self._tools[card_id] = part
        self._tool_started[card_id] = time.monotonic()
        self.turn.publish("tool", {k: part[k] for k in ("id", "agent", "agent_id", "name",
                                                         "status", "args")})
        self._touch()

    def tool_end(self, card_id: str, ok: bool, output: str) -> None:
        part = self._tools.pop(card_id, None)
        if part is None:
            return
        part["status"] = "done" if ok else "error"
        part["output"] = output
        part["duration_ms"] = _ms(self._tool_started.pop(card_id, time.monotonic()))
        self.turn.publish("tool", {k: part[k] for k in ("id", "agent", "agent_id", "name",
                                                         "status", "output", "duration_ms")})
        self._touch()

    def agent_start(self, delegation_id: str, agent: str, parent: str | None,
                    prompt: str | None) -> None:
        if delegation_id in self._agents:
            return
        part = {"type": "agent", "id": delegation_id, "agent": agent, "parent": parent,
                "status": "running", "prompt": _preview_output(prompt), "output": "",
                "duration_ms": None, "usage": None}
        self.parts.append(part)
        self._agents[delegation_id] = part
        self._agent_started[delegation_id] = time.monotonic()
        self.turn.publish("agent", {k: part[k] for k in ("id", "agent", "parent", "status",
                                                          "prompt")})
        self._touch()

    def agent_end(self, delegation_id: str, ok: bool, output: str | None,
                  usage: Any) -> None:
        part = self._agents.pop(delegation_id, None)
        if part is None:
            return
        part["status"] = "done" if ok else "error"
        part["output"] = _preview_output(output)
        part["duration_ms"] = _ms(self._agent_started.pop(delegation_id, time.monotonic()))
        part["usage"] = _usage_numbers(usage) if ok else None
        self.turn.publish("agent", {k: part[k] for k in ("id", "agent", "parent", "status",
                                                          "output", "duration_ms", "usage")})
        self._touch()

    def usage(self, run_usage: Any, model: str | None) -> None:
        """The turn's ``usage`` part and event (once, before ``done``)."""
        input_tokens = _count(getattr(run_usage, "input_tokens", 0))
        output_tokens = _count(getattr(run_usage, "output_tokens", 0))
        agents = [
            {"id": p["id"], "agent": p["agent"],
             "input_tokens": p["usage"]["input_tokens"],
             "output_tokens": p["usage"]["output_tokens"],
             "requests": p["usage"]["requests"], "model": p["usage"]["model"]}
            for p in self.parts if p["type"] == "agent" and p.get("usage")
        ]
        data = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": _count(getattr(run_usage, "cache_read_tokens", 0)),
            "total_tokens": input_tokens + output_tokens,
            "requests": _count(getattr(run_usage, "requests", 0)),
            "tool_calls": _count(getattr(run_usage, "tool_calls", 0)),
            "model": model,
            "duration_ms": self.turn.elapsed_ms(),
            "agents": agents,
        }
        self.parts.append({"type": "usage", **data})
        self.turn.publish("usage", data)

    def file(self, info: dict[str, Any]) -> None:
        file_id = info.get("file_id")
        if file_id in self._file_ids:
            return
        if file_id:
            self._file_ids.add(file_id)
        data = {k: info.get(k) for k in ("file_id", "name", "media_type", "size")}
        # A dashboard's card reads "Dashboard · <title> · n widgets".
        data.update({k: info[k] for k in ("title", "widgets") if k in info})
        self.parts.append({"type": "file", **data})
        self.turn.publish("file", data)
        self._touch()

    def files_from(self, stored: list[dict[str, Any]]) -> None:
        """A card for each file of the run that has none yet.

        The document tools emit theirs from the event stream; a file another
        tool stored through ``docgen.store_file`` (a specialist's or an admin
        agent's own tool) is only in the run context's list, and would
        otherwise never reach the viewer, which reads ``file`` parts.
        """
        for info in stored:
            if info.get("file_id"):
                self.file(info)

    def set_note(self, text: str) -> None:
        self.note = text
        self.turn.publish("note", {"text": text})
        self._noted = True

    def memory(self, data: dict[str, Any]) -> None:
        """A note the agent saved or deleted (``memory_tools``)."""
        self.parts.append({"type": "memory", **data})
        self.turn.publish("memory", data)
        self._touch()

    def confirm(self, card: dict[str, Any]) -> None:
        """A stored confirmation card (``agents/connectors/confirmations.py``):
        the part keeps its id, the event is the card."""
        self.parts.append({"type": "confirm", "id": card["id"]})
        self.turn.publish("confirm", card)
        self._touch()

    def connector(self, part: dict[str, Any]) -> None:
        """A connector that needs a sign-in; one part per connector."""
        data = {"type": "connector", **part}
        same = [i for i, p in enumerate(self.parts) if p["type"] == "connector"
                and p.get("connector_id") == part.get("connector_id")]
        if same:
            self.parts[same[0]] = data
        else:
            self.parts.append(data)
        self.turn.publish("connector", part)
        self._touch()

    def message(self, text: str) -> None:
        self.parts.append({"type": "note", "text": text})
        self.turn.publish("message", {"text": text})
        self._touch()

    def close_open_tools(self) -> None:
        """Close what is still running: tool cards, then delegations (both
        ``error``, output "not finished"). Idempotent."""
        for card_id in list(self._tools):
            self.tool_end(card_id, False, "not finished")
        for delegation_id in reversed(list(self._agents)):
            self.agent_end(delegation_id, False, "not finished", None)

    @property
    def text_so_far(self) -> str:
        return "".join(p["text"] for p in self.parts if p["type"] == "text")

    # -- the progress sink (specialists) ------------------------------------
    def sink(self, update: ProgressUpdate) -> None:
        if update.kind == "note":
            if update.text:
                self.set_note(update.text)
        elif update.kind == "message":
            if update.text:
                self.message(update.text)
        elif update.kind == "delegation_start":
            self.delegations += 1
            if update.delegation_id:
                self.agent_start(update.delegation_id, update.agent, update.parent,
                                 update.prompt)
            if update.text:
                self.set_note(update.text)
        elif update.kind == "delegation_end":
            self.delegations = max(0, self.delegations - 1)
            if update.delegation_id:
                self.agent_end(update.delegation_id, update.ok, update.output, update.usage)
            if self.delegations == 0:
                self.set_note(COMPOSING)
        elif update.kind == "tool_start":
            # A specialist consulting a peer: its own `delegate_*` call is an
            # `agent` card already (the peer's delegation_start), as the
            # orchestrator's delegate calls are suppressed in `handler`.
            if (update.tool_name or "").startswith(DELEGATE_PREFIX):
                return
            raw = update.tool_call_id or uuid4().hex
            card_id = f"spec:{uuid4().hex}"
            self._card_ids[raw] = card_id
            self.tool_start(card_id, update.agent, update.tool_name or "tool", update.args,
                            agent_id=update.delegation_id)
        elif update.kind == "tool_end":
            raw = update.tool_call_id or ""
            card_id = self._card_ids.pop(raw, None)
            if card_id is not None:
                self.tool_end(card_id, update.ok, _preview_output(update.output))

    # -- the orchestrator's event stream ------------------------------------
    async def handler(self, _ctx: Any, events: AsyncIterator[Any]) -> None:
        async for event in events:
            if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                self.text(event.part.content)
            elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                self.text(event.delta.content_delta)
            elif isinstance(event, FunctionToolCallEvent):
                part = event.part
                if part.tool_name.startswith(DELEGATE_PREFIX):
                    self._suppressed.add(part.tool_call_id)
                    continue
                try:
                    args = part.args_as_dict()
                except Exception:  # noqa: BLE001
                    args = None
                self.tool_start(f"own:{part.tool_call_id}", self.agent_label,
                                part.tool_name, args)
            elif isinstance(event, FunctionToolResultEvent):
                result = event.result
                if result.tool_call_id in self._suppressed:
                    continue
                failed = isinstance(result, RetryPromptPart)
                content = getattr(result, "content", None)
                if result.tool_name in TOOL_NAMES:
                    output = _docgen_output(content)
                    if isinstance(content, dict) and "error" in content:
                        failed = True
                else:
                    # An admin specialist run straight has its own tools here:
                    # the registry's preview keeps the fixed-form lines of the
                    # tools whose results are never stored (SharePoint,
                    # Bitbucket).
                    output = _preview_output(_short_tool_output(result))
                    # A memory tool's refusal is its return value, not a raise.
                    failed = failed or (is_memory_tool(result.tool_name)
                                        and memory_error(content))
                    failed = failed or self.refused(result.tool_name, content)
                self.tool_end(f"own:{result.tool_call_id}", not failed, output)
                if (not failed and result.tool_name in TOOL_NAMES
                        and isinstance(content, dict) and content.get("file_id")):
                    self.file(content)

    # -- the heartbeat -------------------------------------------------------
    async def heartbeat(self, quiet: float, poll: float) -> None:
        """A "Working…" note after ``quiet`` seconds without an event (the
        run passes its own settings, which tests patch on ``run``)."""
        while not self.finished:
            await asyncio.sleep(poll)
            if self.finished or self._noted or self._tools:
                continue
            if time.monotonic() - self.last_activity >= quiet:
                self.set_note(self.note or WORKING)
