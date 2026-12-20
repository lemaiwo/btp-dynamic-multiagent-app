"""Approval steps of a workflow: wait, decide, resume, settle.

A workflow step of kind ``approval`` pauses an item (in a branch or in the
join) or the main line (before the fan-out) until an admin decides. The run
task does not stay alive while a person thinks: reaching the step writes a
``workflow_approvals`` row with what the approver reads (``text``) and a small
JSON continuation (``state_json``: where the run stood, the sources the step
received, the item), and the run task goes on with the other items or ends.

* ``wait_here`` is called by ``workflow_runner._run_any_step`` for such a
  step: step run and item run ``waiting``, the approval row written in the
  same transaction, then ``ApprovalPending`` (NOT a ``_WorkflowError``: it
  is no failure, and every caller that catches failures lets it through).
* ``decide`` records a decision (one conditional UPDATE: one decision wins).
  A rejection (or expiry) closes the item (or the run) at once; an approval
  starts ``resume`` in a task of its own.
* ``resume`` continues from the stored place with the runner's own
  functions (``_drive_item`` / ``_run_item_rest`` for an item,
  ``_execute_workflow_run`` with ``resume_after`` for the main line), bounded
  by the workflow's ``run_timeout_seconds``. It runs in an EMPTY context:
  nothing of the deciding admin's request (above all ``current_jwt``) is
  inherited; every agent step binds its run-as principal through
  ``run_as`` exactly as a scheduled run does.
* ``settle_run`` computes the run's status from its item rows under a
  per-run lock: anything still waiting or continuing -> ``waiting``, else
  ``failed`` / ``partial`` / ``success`` by the runner's rule.
* ``expire_due`` (the daily retention pass), ``sweep_resuming_at_startup``
  and ``cancel_all`` (shutdown) close what a clock or a restart leaves; they
  live in ``agents/workflow_approval_sweeps.py`` and are re-exported here.

The step kind ``input`` (``agents/step_input.py``) waits the same way, in the
same table (``kind`` ``input``): ``text`` is the question (then the sources'
blocks), the decision is ``answer`` (with the person's text) or ``reject``
(declined), and an answer goes on as one more source, ``input#<position>``.

One app instance is assumed, as everywhere in the runners: the per-run lock
and the continuation tasks are in memory.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import unicodedata
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, NoReturn

from agents.auth import current_claims, display_name
from agents.db import (
    OPEN_PART_STATUSES,
    RESUME_RUNNING,
    SessionLocal,
    create_step_run,
    create_workflow_approval,
    decide_workflow_approval,
    finish_item_run,
    finish_step_run,
    finish_workflow_approval_resume,
    get_workflow,
    get_workflow_approval,
    get_workflow_parts,
    get_workflow_run,
    interrupt_stalled_item,
    list_item_runs,
    list_workflow_approvals,
    run_has_open_approvals,
    set_item_run_open,
    set_step_run_waiting,
)
from agents.errors import exception_class
from agents.notifications import principal_key
from agents.step_input import ANSWER_NOT_ALLOWED_TEXT as _ANSWER_NOT_ALLOWED
from agents.step_input import INPUT_KIND, check_answer
from agents.step_kinds import APPROVAL_KIND, approval_config, input_config, step_label

logger = logging.getLogger(__name__)

# What the approver reads is cut here (the continuation keeps the full text,
# and an approved step hands the full sources on).
APPROVAL_TEXT_MAX = 60_000
TEXT_CUT_MARKER = (
    "[The text was cut at 60,000 characters here. The next step receives "
    "it whole.]"
)

DECISIONS = ("approve", "reject", "expire", "answer")
# What each kind may be decided with (``expire`` is the retention pass's).
_KIND_DECISIONS = {
    APPROVAL_KIND: ("approve", "reject", "expire"),
    INPUT_KIND: ("answer", "reject", "expire"),
}
# The fixed refusals of a decision that does not fit the kind (422).
INPUT_DECISION_TEXT = "An input step takes the decision answer or reject"
APPROVAL_DECISION_TEXT = "An approval step takes the decision approve or reject"

# An admin's note on a decision: at most this long, one or more lines of text
# (line feeds and tabs allowed, any other control character refused, and a
# lone surrogate, which no database column can store).
NOTE_MAX = 2_000
NOTE_TYPE_TEXT = "note: must be text"
NOTE_LONG_TEXT = "note: must be at most 2,000 characters"
NOTE_CONTROL_TEXT = (
    "note: must not hold control characters other than line feeds and tabs"
)
_NOTE_ALLOWED_CONTROLS = frozenset("\n\t")

# Fixed texts written to rows (never a value a caller sent).
EXPIRED_STEP_TEXT = "The approval expired before anybody decided."
EXPIRED_INPUT_TEXT = "The input expired before anybody answered."
RESTART_TEXT = "Interrupted (app restart) while the approved continuation ran."
RESTART_RUN_TEXT = (
    "Run was interrupted (app restart) while an approved continuation ran."
)
CANCEL_RUN_TEXT = (
    "Run was interrupted (app shutting down) while an approved continuation ran."
)
ENDED_TEXT = "Interrupted: the approved continuation ended before the item finished."
ENDED_RUN_TEXT = (
    "Run was interrupted: the approved continuation ended before it finished."
)

# The run statuses a settle may still change; any other one is an outcome.
_SETTLEABLE = ("running", "waiting")
# How long after its decision a rejection that did not finish is left to the
# decision still acting on it, before `finish_rejections` completes it.
SETTLE_GRACE = timedelta(minutes=10)

# Continuation tasks, kept referenced (asyncio holds weak references only).
_tasks: set[asyncio.Task] = set()



class _RunLock:
    """The settle lock of one run, with the number of callers that hold or
    wait for it and whether the run was last seen with an outcome."""

    __slots__ = ("lock", "users", "final")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0
        self.final = False


# One lock per run id: a settle reads the item rows and writes the run row,
# and two settles of one run (two continuations ending together) must not
# interleave between the two. An entry is removed only when nobody holds or
# waits for it AND the run has an outcome (see ``_settling``).
_settle_locks: dict[str, _RunLock] = {}

# Item continuations per workflow, held to its `max_parallel_items` (the first
# pass has its own semaphore; a main-line continuation runs its items under
# that one). Per process and per event loop, made on demand and keyed by the
# workflow id AND the size, so a changed size takes effect for the next ones.
_item_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _continuation_slots(workflow) -> asyncio.Semaphore:
    size = max(1, int(getattr(workflow, "max_parallel_items", 1) or 1))
    per_loop = _item_slots.setdefault(asyncio.get_running_loop(), {})
    key = (workflow.id, size)
    slots = per_loop.get(key)
    if slots is None:
        slots = per_loop[key] = asyncio.Semaphore(size)
    return slots


class ApprovalPending(Exception):
    """A run reached an approval step and now waits; not a failure."""

    def __init__(self, approval_id: str):
        super().__init__(approval_id)
        self.approval_id = approval_id


class ApprovalStepFailed(Exception):
    """An approval step could not wait (its stored config does not validate).

    The step run is recorded ``failed`` first; the runner turns this into
    its ``_WorkflowError``, so the item (or the run) fails as for any step.
    """


class ApprovalNotFound(LookupError):
    """No approval with that id."""


class AlreadyDecided(Exception):
    """The approval is no longer waiting: somebody (or the expiry) decided.

    ``kind`` is the step kind of the row (``approval`` or ``input``), so a
    route can word its refusal for what the person was asked."""

    def __init__(self, approval_id: str, kind: str = APPROVAL_KIND) -> None:
        super().__init__(approval_id)
        self.kind = kind


class DecisionNotForKind(ValueError):
    """``approve`` on an input step, or ``answer`` on an approval step; the
    text is ``INPUT_DECISION_TEXT`` / ``APPROVAL_DECISION_TEXT`` (a
    ``ValueError``: the routes answer it 422). Nothing was decided."""


class ApprovalExpired(AlreadyDecided):
    """The approval is (now) ``expired``: past its ``expires_at`` before a
    decision. A subclass, so a caller that only knows ``AlreadyDecided``
    still refuses; the admin route tells the two apart."""


def check_note(note: Any) -> str | None:
    """The note of a decision, or a ``ValueError`` naming the field and the
    rule, never the value. ``None`` and ``""`` are no note.

    ``decide`` applies it, so a caller other than the admin route (which
    gives the same rules as its 422 texts) cannot store a note the route
    would refuse.
    """
    if note is None or note == "":
        return None
    if not isinstance(note, str):
        raise ValueError(NOTE_TYPE_TEXT)
    if len(note) > NOTE_MAX:
        raise ValueError(NOTE_LONG_TEXT)
    for ch in note:
        category = unicodedata.category(ch)
        if (category == "Cc" and ch not in _NOTE_ALLOWED_CONTROLS) or category == "Cs":
            raise ValueError(NOTE_CONTROL_TEXT)
    return note


def _is_past(expires_at: datetime | None, now: datetime) -> bool:
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        # SQLite and SAP HANA hand a timestamp back naive; it was written UTC.
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= now


def render_text(sources: list[tuple[str, str]]) -> str:
    """What the approver reads: one ``## From <name>`` block per source.

    Cut at ``APPROVAL_TEXT_MAX`` characters with ``TEXT_CUT_MARKER`` on a
    line of its own. Text only: the UIs render it as text, never as HTML.
    """
    text = "\n\n".join(
        f"## From {name}\n{(body or '').strip()}" for name, body in sources
    )
    if len(text) > APPROVAL_TEXT_MAX:
        text = text[:APPROVAL_TEXT_MAX] + "\n" + TEXT_CUT_MARKER
    return text


def input_text(question: str, sources: list[tuple[str, str]]) -> str:
    """What the person reads at an input step: the question, then the
    sources' blocks (``render_text``), cut as an approval's text is."""
    if not sources:
        text = question
    else:
        text = f"{question}\n\n" + "\n\n".join(
            f"## From {name}\n{(body or '').strip()}" for name, body in sources
        )
    if len(text) > APPROVAL_TEXT_MAX:
        text = text[:APPROVAL_TEXT_MAX] + "\n" + TEXT_CUT_MARKER
    return text


def question_of(row) -> str | None:
    """An input step's question as its config said it (kept in the
    continuation); ``None`` for an approval or a continuation that does
    not read."""
    if (getattr(row, "kind", None) or APPROVAL_KIND) != INPUT_KIND:
        return None
    value = _state(row).get("question")
    return value if isinstance(value, str) else None


def _continued_sources(snap, state: dict) -> list[tuple[str, str]]:
    """What the steps after a decided waiting step receive: the sources it
    received, plus, for an answered input step, ``input#<position>`` with
    the answer."""
    sources = _sources(state.get("sources"))
    if (getattr(snap, "kind", None) or APPROVAL_KIND) == INPUT_KIND:
        sources.append((step_label(INPUT_KIND, snap.position), snap.answer or ""))
    return sources


def _snap(row) -> SimpleNamespace:
    """The approval row's columns, detached from its session."""
    return SimpleNamespace(**{
        c.name: getattr(row, c.name) for c in row.__table__.columns
    })


def _state(snap) -> dict[str, Any]:
    """The stored continuation; ``{}`` for one that does not read."""
    try:
        state = json.loads(snap.state_json or "{}")
    except (TypeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _sources(value) -> list[tuple[str, str]]:
    """A stored ``[[name, text], ...]`` list back as pairs."""
    out: list[tuple[str, str]] = []
    for pair in value or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            out.append((str(pair[0]), "" if pair[1] is None else str(pair[1])))
    return out


# ---------------------------------------------------------------------------
# Waiting
# ---------------------------------------------------------------------------
async def wait_here(
    *,
    run_id: str,
    workflow,
    item_run_id: str | None,
    step,
    sources: list[tuple[str, str]],
    wait: dict | None,
) -> NoReturn:
    """Record that the run waits at this approval (or input) step, then
    raise ``ApprovalPending``.

    The step run is opened like any step's (``agent_name`` ``approval``);
    then, in ONE transaction, it is set ``waiting``, the item run (if any)
    ``waiting``, and the approval row written with the continuation:
    ``{"place": "main"|"branch"|"join", "position", "branch_key",
    "sources": [[name, text], ...], "item": {...}|null, "done_sources":
    [[name, text], ...], "fan_agent": <name>}``. ``wait`` carries what only
    the caller knows (place, item, fan-out agent, the branches done).

    An input step (``kind`` ``input``) records the same, with its question
    as the start of ``text`` and in the continuation (``"question"``).
    """
    kind = INPUT_KIND if getattr(step, "kind", None) == INPUT_KIND else APPROVAL_KIND
    async with SessionLocal() as session:
        step_run = await create_step_run(
            session, run_id=run_id, item_run_id=item_run_id,
            branch_key=step.branch_key, position=step.position,
            agent_name=kind,
        )
    try:
        read = input_config if kind == INPUT_KIND else approval_config
        config = read(getattr(step, "config_json", None))
    except ValueError as e:
        message = f"Step {step.position} ({kind}) has an invalid config: {e}"
        async with SessionLocal() as session:
            await finish_step_run(session, step_run.id, status="failed", error=message)
        raise ApprovalStepFailed(message) from None

    pairs = [(name, "" if text is None else str(text)) for name, text in sources]
    state: dict[str, Any] = {
        "place": "main", "item": None, "done_sources": [], "fan_agent": None,
    }
    state.update(wait or {})
    state["position"] = step.position
    state["branch_key"] = step.branch_key
    state["sources"] = [[name, text] for name, text in pairs]
    if kind == INPUT_KIND:
        state["question"] = config.question
        text = input_text(config.question, pairs)
    else:
        text = render_text(pairs)
    try:
        async with SessionLocal() as session:
            await set_step_run_waiting(session, step_run.id, commit=False)
            if item_run_id is not None:
                await set_item_run_open(session, item_run_id, status="waiting",
                                        commit=False)
            row = await create_workflow_approval(
                session,
                workflow_run_id=run_id,
                workflow_id=workflow.id,
                step_run_id=step_run.id,
                position=step.position,
                title=config.title,
                text=text,
                state_json=json.dumps(state, ensure_ascii=False),
                item_run_id=item_run_id,
                branch_key=step.branch_key,
                expires_after_hours=config.expires_after_hours,
                kind=kind,
            )
            approval_id = row.id
    except Exception as e:  # noqa: BLE001
        # Nothing of that transaction was kept (the step run is still
        # `running`, the item as it was): close the step as failed so it does
        # not stay `running`, and fail the item (or the run) like any step.
        # The exception's class only: its text can hold the database URL.
        logger.warning("Workflow run %s: %s at step %s could not be stored (%s)",
                       run_id, kind, step.position, exception_class(e))
        message = (f"Step {step.position} ({kind}) could not record its "
                   f"{kind} ({exception_class(e)}).")
        async with SessionLocal() as session:
            await finish_step_run(session, step_run.id, status="failed", error=message)
        raise ApprovalStepFailed(message) from None
    logger.info("Workflow run %s waits for %s %s at step %s",
                run_id, kind, approval_id, step.position)
    raise ApprovalPending(approval_id)


# ---------------------------------------------------------------------------
# Settling
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _settling(run_id: str):
    """Hold the run's settle lock.

    The entry counts its users (holding or waiting) from before the wait:
    removing it while a caller still waits on its lock would let the next
    caller make a second lock and settle beside that one. It goes when the
    last user leaves and the run has an outcome, so the table does not grow
    with finished runs.
    """
    entry = _settle_locks.get(run_id)
    if entry is None:
        entry = _settle_locks[run_id] = _RunLock()
    entry.users += 1
    try:
        async with entry.lock:
            yield entry
    finally:
        entry.users -= 1
        if entry.users == 0 and entry.final and _settle_locks.get(run_id) is entry:
            del _settle_locks[run_id]


def _summary(total: int, succeeded: int, failed: int, skipped: int,
             rejected: int, waiting: int, later: int, inputs: int = 0) -> str:
    """The runner's item summary, plus the approval counts when not 0.

    ``waiting`` counts every open item; ``inputs`` of them wait at an input
    step and are named apart (``waiting for input``).
    """
    extra = ""
    if rejected:
        extra += f", {rejected} rejected"
    if waiting - inputs > 0:
        extra += f", {waiting - inputs} waiting for approval"
    if inputs:
        extra += f", {inputs} waiting for input"
    if later:
        extra += f", {later} waiting for a later run"
    return (
        f"{total} item(s): {succeeded} succeeded, {failed} failed, "
        f"{skipped} skipped{extra}."
    )


def _what(row) -> str:
    """``input`` for an input step's row, else ``approval``."""
    return "input" if (getattr(row, "kind", None) or APPROVAL_KIND) == INPUT_KIND else "approval"


async def settle_run(
    run_id: str, *, items_total: int | None = None, force: bool = False
) -> str | None:
    """Write the run's status from its item rows; answers the status written.

    Under the run's lock (``_settling``). A ``running`` run is left alone
    unless ``force``: that is the run task itself, which settles at its own
    end (``force=True`` from ``_run_items`` and ``_run_main_line``). An
    outcome (``success``, ``rejected`` ...) is left alone, with one exception:
    an ``interrupted`` run (a restart or shutdown during its first pass) that
    has an approval of an item is recomputed once none of its approvals is
    open any more, so an item approved after the restart is counted. While
    one is open it stays ``interrupted``; without item approvals it is never
    touched.

    Open approvals (one ``waiting``, or a continuation still running) ->
    ``waiting``; else the runner's rule: any failed (or interrupted) item ->
    ``partial`` (when something succeeded or was skipped) or ``failed``;
    else ``success``. Rejected items count in ``items_skipped`` and are
    named in the summary. ``items_total`` is the number of listed items
    (the first settle of a run passes it; later ones read the stored count),
    so the items the fan-out cap left for a later run are still named.
    Without item rows the summary names the main-line approval: ``Waiting
    for approval at step n.`` or, while its continuation runs, ``Continuing
    after approval at step n.``. A run that was ``waiting`` and stays
    ``waiting`` keeps its ``finished_at`` (the notifications would count it
    unread again).
    """
    from agents import workflow_runner as runner

    async with _settling(run_id) as entry:
        async with SessionLocal() as session:
            run = await get_workflow_run(session, run_id)
            if run is None:
                entry.final = True
                return None
            status, error = run.status, run.error
            open_now = await run_has_open_approvals(session, run_id)
            entry.final = status not in _SETTLEABLE and not open_now
            if status == "running" and not force:
                return None
            run_approvals = []
            if status == "interrupted" or (open_now and status in _SETTLEABLE):
                run_approvals = await list_workflow_approvals(session, run_id=run_id)
            if status not in _SETTLEABLE:
                recompute = (status == "interrupted" and not open_now and any(
                    a.item_run_id is not None for a in run_approvals))
                if not recompute:
                    return None
            else:
                # Only this rule names the error of a settled run: the reason
                # an interrupted run was interrupted stays readable.
                error = None
            stored_total = int(run.items_total or 0)
            items = await list_item_runs(session, run_id)
            statuses = [i.status for i in items]

        total = max(items_total if items_total is not None else stored_total,
                    len(statuses))
        succeeded = statuses.count("success")
        rejected = statuses.count("rejected")
        skipped = statuses.count("skipped") + rejected
        open_items = sum(1 for s in statuses if s in OPEN_PART_STATUSES)
        later = max(0, total - len(statuses))
        if open_now:
            failed = len(statuses) - succeeded - skipped - open_items
            new_status = "waiting"
            main_waiting = next((a for a in run_approvals
                                 if a.item_run_id is None and a.status == "waiting"), None)
            main_running = next((a for a in run_approvals
                                 if a.item_run_id is None
                                 and a.resume_status == RESUME_RUNNING), None)
            if not statuses and main_waiting is not None:
                summary = (f"Waiting for {_what(main_waiting)} at step "
                           f"{main_waiting.position}.")
            elif not statuses and main_running is not None:
                summary = (f"Continuing after {_what(main_running)} at step "
                           f"{main_running.position}.")
            else:
                inputs = len({a.item_run_id for a in run_approvals
                              if a.item_run_id is not None and a.status == "waiting"
                              and (a.kind or APPROVAL_KIND) == INPUT_KIND})
                summary = _summary(total, succeeded, failed, skipped, rejected,
                                   open_items, later, inputs=min(inputs, open_items))
        else:
            # Nothing open: an item still `running` or `waiting` is a ghost.
            failed = len(statuses) - succeeded - skipped
            if failed:
                new_status = "partial" if succeeded or skipped else "failed"
            elif status == "interrupted":
                # The first pass was cut off: items it never reached have no
                # rows, so a recomputed interrupted run is `partial` at best
                # (its error, the interruption's reason, is kept).
                new_status = "partial"
            else:
                new_status = "success"
            summary = _summary(total, succeeded, failed, skipped, rejected, 0, later)
        counts = {"items_total": total, "items_succeeded": succeeded,
                  "items_failed": failed, "items_skipped": skipped}
        await runner._finalize(
            run_id, status=new_status, summary=summary, error=error, counts=counts,
            keep_finished_at=(status == "waiting" and new_status == "waiting"),
        )
        entry.final = new_status != "waiting"
    return new_status


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------
async def decide(
    approval_id: str,
    decision: str,
    principal: str | None,
    note: str | None = None,
    *,
    answer: str | None = None,
) -> dict[str, Any]:
    """Record a decision on a waiting approval and act on it.

    ``decision`` is ``approve``, ``reject`` or ``expire`` (the expiry pass;
    the admin route offers the first two only): anything else is a
    ``ValueError("decision: ...")``. ``ApprovalNotFound`` for an unknown id,
    ``AlreadyDecided`` when it is no longer waiting (one conditional UPDATE:
    of two decisions at once exactly one wins, and nothing runs twice).

    Reject / expire: step run ``rejected``, the item's remaining steps
    ``skipped``, the item run ``rejected`` (main line: the run ``rejected``),
    then the run is settled. Approve: step run ``success`` with the approval
    text as its output, then ``resume`` in a task of its own, in an empty
    context: the continuation never carries the deciding admin's token.
    Answers the approval's ``to_dict()`` (without text) after the decision.

    ``note`` goes through ``check_note`` (``ValueError("note: ...")``).

    An input step takes ``answer`` (with ``answer``, checked by
    ``step_input.check_answer``: a ``ValueError("answer: ...")``) or
    ``reject``; an approval takes ``approve`` or ``reject``. ``answer`` with
    any other decision is a ``ValueError``; a decision that does not fit the
    stored kind is ``DecisionNotForKind`` (before anything is decided). An
    answer goes on as for an approve: step run ``success`` with the answer as
    its output, the answer stored on the row, and the continuation receives
    it as ``input#<position>``. The answer is never logged.

    A late decision: an approve or reject of an approval whose
    ``expires_at`` has passed (the retention pass runs once a day, so a
    waiting row can be overdue) expires it right here, exactly as the pass
    would (no ``decided_by``, no note), and raises ``ApprovalExpired``; an
    approval already ``expired`` raises it too.

    ``decided_by`` is ``principal_key(principal)``: a principal over 255
    characters is stored as its ``sha256:<hex>`` digest; ``decided_by_name``
    is ``auth.display_name`` of the bound ``current_claims`` (never the
    body, never logged; none for an expiry). A rejection whose
    writes fail after the decision is stored is logged by exception class and
    the decision still answered (or ``ApprovalExpired`` raised): the stored
    decision stands, and ``finish_rejections`` completes the rest.
    """
    if not isinstance(decision, str) or decision not in DECISIONS:
        raise ValueError("decision: must be approve, reject or expire")
    note = check_note(note)
    if decision == "answer":
        answer = check_answer(answer)
    elif answer is not None:
        raise ValueError(_ANSWER_NOT_ALLOWED)
    async with SessionLocal() as session:
        row = await get_workflow_approval(session, approval_id)
        if row is None:
            raise ApprovalNotFound(approval_id)
        snap = _snap(row)
        kind = snap.kind or APPROVAL_KIND
        if decision not in _KIND_DECISIONS.get(kind, ()):
            raise DecisionNotForKind(
                INPUT_DECISION_TEXT if kind == INPUT_KIND else APPROVAL_DECISION_TEXT
            )
        late = (decision != "expire" and snap.status == "waiting"
                and _is_past(snap.expires_at, datetime.now(timezone.utc)))
        effective = "expire" if late else decision
        won = snap.status == "waiting" and await decide_workflow_approval(
            session, approval_id, decision=effective,
            decided_by=None if late or not principal else principal_key(principal),
            decided_by_name=None if late or not principal else display_name(
                current_claims.get()),
            note=None if late else note,
            answer=None if late else answer,
        )
        if not won:
            # Who won is told by what is stored now (one read, after the
            # conditional UPDATE that did not reach the row).
            await session.refresh(row)
            stored = row.status
    if not won:
        if stored == "expired":
            raise ApprovalExpired(approval_id, kind)
        raise AlreadyDecided(approval_id, kind)
    if late:
        logger.info("Workflow approval %s expired: a decision by %s came after "
                    "its expiry", approval_id, principal or "-")
    else:
        logger.info("Workflow approval %s decided: %s by %s",
                    approval_id, decision, principal or "-")
    decision = effective

    if decision in ("approve", "answer"):
        try:
            async with SessionLocal() as session:
                await finish_step_run(
                    session, snap.step_run_id, status="success",
                    output=answer if decision == "answer" else snap.text,
                )
        except Exception as exc:  # noqa: BLE001
            # The decision stands and the continuation is claimed; only the
            # step's row says `waiting` a while longer.
            logger.warning("Approval %s: the step run could not be marked "
                           "approved (%s)", approval_id, type(exc).__name__)
        _spawn(resume(approval_id))
    else:
        try:
            await _apply_rejection(snap, expired=decision == "expire")
        except Exception as exc:  # noqa: BLE001
            # The decision is stored: the caller is told what was decided,
            # not a 500. The rest is finished by `finish_rejections` (the
            # retention pass, also at startup); until then the run stays
            # `waiting`, never settled with a ghost item.
            logger.warning("Approval %s: the rejection could not be applied (%s)",
                           approval_id, exception_class(exc))
    if late:
        raise ApprovalExpired(approval_id, kind)

    async with SessionLocal() as session:
        row = await get_workflow_approval(session, approval_id)
        return row.to_dict() if row is not None else {"id": approval_id}


def _spawn(coro) -> asyncio.Task:
    """Start a continuation in an EMPTY context and keep it referenced.

    ``create_task`` would copy the caller's context: the decision arrives in
    an admin's request, whose ``current_jwt`` / ``current_principal`` /
    ``current_claims`` the continuation must not run with.
    """
    task = asyncio.get_running_loop().create_task(
        coro, context=contextvars.Context()
    )
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def _remaining_steps(snap, state: dict) -> list:
    """The steps a rejection skips, read from the definition as it is now.

    Main line: every main-line step after the approval (the fan-out and the
    join included, as a condition's ``stop`` does). Join: the join's steps
    after it. Branch: the rest of that branch, the item's later selected
    branches, then the join. Best effort: reporting detail only.
    """
    from agents import workflow_runner as runner

    try:
        async with SessionLocal() as session:
            wf_row = await get_workflow(session, snap.workflow_id)
            if wf_row is None:
                return []
            branches, steps = await get_workflow_parts(session, snap.workflow_id)
            workflow = runner._snapshot([wf_row])[0]
            branches, steps = runner._snapshot(branches), runner._snapshot(steps)
        main_line, branch_steps, _fan, _before, after = runner._layout(steps)
        place = state.get("place")
        if place == "main" or snap.item_run_id is None:
            index = runner._approval_index(main_line, snap.position)
            return [] if index is None else main_line[index + 1:]
        if place == "join":
            index = runner._approval_index(after, snap.position)
            return [] if index is None else after[index + 1:]
        group = branch_steps.get(snap.branch_key, [])
        index = runner._approval_index(group, snap.position)
        remaining = [] if index is None else list(group[index + 1:])
        try:
            item = runner.WorkItem(**(state.get("item") or {}))
            selected = runner._selected_branches(
                snap.workflow_run_id, workflow, branches, item
            )
        except Exception:  # noqa: BLE001
            selected = []
        keys = [b.key for b in selected]
        if snap.branch_key in keys:
            for key in keys[keys.index(snap.branch_key) + 1:]:
                remaining.extend(branch_steps.get(key, []))
        return remaining + list(after)
    except Exception:  # noqa: BLE001
        logger.exception("Approval %s: could not read the steps it skips", snap.id)
        return []


async def _apply_rejection(snap, *, expired: bool, step: bool = True) -> None:
    """A rejected (or expired) approval: close its step, item or run, then
    settle the run.

    ``step=False`` (``finish_rejections``): the step run and its skipped
    steps were written by the first attempt; only the item or run is left.
    Raises when a write fails, and then does NOT settle: a settle now would
    count the item that still says ``waiting`` as failed and give the run an
    outcome that no later settle changes. The run stays ``waiting`` until
    ``finish_rejections`` completes it.
    """
    from agents import workflow_runner as runner

    run_id = snap.workflow_run_id
    is_input = (getattr(snap, "kind", None) or APPROVAL_KIND) == INPUT_KIND
    expired_text = EXPIRED_INPUT_TEXT if is_input else EXPIRED_STEP_TEXT
    if step:
        async with SessionLocal() as session:
            await finish_step_run(
                session, snap.step_run_id, status="rejected",
                error=expired_text if expired else None,
            )
        await runner._record_skipped_steps(
            run_id, snap.item_run_id, await _remaining_steps(snap, _state(snap))
        )
    if snap.item_run_id is not None:
        async with SessionLocal() as session:
            await finish_item_run(
                session, snap.item_run_id, status="rejected",
                error=expired_text if expired else None,
            )
    else:
        if is_input:
            what = "expired before an answer" if expired else "was declined"
        else:
            what = "expired before a decision" if expired else "was rejected"
        await runner._finalize(
            run_id, status="rejected",
            summary=f"Step {snap.position} ({_what(snap)}) {what}.",
        )
    await settle_run(run_id)


# ---------------------------------------------------------------------------
# Resuming
# ---------------------------------------------------------------------------
async def resume(approval_id: str) -> None:
    """Continue a run after an approved approval step.

    Never raises but cancellation. Whatever happens, the continuation is
    marked finished and the run settled afterwards (also after a failure
    or a cancel, which leaves the item ``interrupted``).
    """
    from agents import workflow_runner as runner
    from agents.nexus.context import nexus_run

    snap = None
    cancelled = False
    try:
        async with SessionLocal() as session:
            row = await get_workflow_approval(session, approval_id)
            if row is None:
                return
            snap = _snap(row)
        state = _state(snap)
        with nexus_run(snap.workflow_run_id):
            if snap.item_run_id is None:
                # The main line: the runner's own run function, from after
                # this step, with the sources it received.
                await runner._execute_workflow_run(
                    snap.workflow_run_id, snap.workflow_id,
                    resume_after=snap.position,
                    previous=_continued_sources(snap, state),
                )
            else:
                await _resume_item(snap, state)
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception:  # noqa: BLE001
        logger.exception("Continuation of approval %s failed", approval_id)
        if snap is not None and snap.item_run_id is not None:
            await _fail_item(snap.item_run_id, "The continuation failed.")
    finally:
        if snap is not None:
            # Before the continuation counts as finished: while it is still
            # open, no pass settles the run beside this.
            await _close_stalled(snap, cancelled=cancelled)
            try:
                async with SessionLocal() as session:
                    await finish_workflow_approval_resume(session, approval_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Approval %s: could not close its continuation (%s)",
                               approval_id, type(exc).__name__)
            try:
                await settle_run(snap.workflow_run_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Workflow run %s could not be settled (%s)",
                               snap.workflow_run_id, type(exc).__name__)


async def _close_stalled(snap, *, cancelled: bool) -> None:
    """What a continuation that ended left open becomes ``interrupted``.

    Its item (or, on the main line, its run) still ``waiting`` or
    ``running`` without a ``waiting`` approval of its own: the continuation
    ended before it set the item ``running`` (a cancel during the preflight
    or the wait for a slot) or before it recorded an outcome. Never raises.
    """
    from agents import workflow_runner as runner

    try:
        if snap.item_run_id is not None:
            text = runner._cancel_message({"timed_out": False}) if cancelled else ENDED_TEXT
            async with SessionLocal() as session:
                await interrupt_stalled_item(session, snap.item_run_id, error=text,
                                             approval_id=snap.id)
            return
        async with SessionLocal() as session:
            run = await get_workflow_run(session, snap.workflow_run_id)
            if run is None or run.status not in _SETTLEABLE:
                return
            others = [a for a in await list_workflow_approvals(
                session, run_id=snap.workflow_run_id)
                if a.id != snap.id and (a.status == "waiting"
                                        or a.resume_status == RESUME_RUNNING)]
        if not others:
            await runner._finalize(
                snap.workflow_run_id, status="interrupted",
                error=CANCEL_RUN_TEXT if cancelled else ENDED_RUN_TEXT,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Approval %s: what its continuation left open could not be "
                       "closed (%s)", snap.id, exception_class(exc))


async def _fail_item(item_run_id: str, message: str) -> None:
    try:
        async with SessionLocal() as session:
            await finish_item_run(session, item_run_id, status="failed", error=message)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Item run %s could not be marked failed (%s)",
                       item_run_id, type(exc).__name__)


async def _resume_item(snap, state: dict) -> None:
    """The rest of one item after an approval in a branch or the join."""
    from agents import workflow_runner as runner

    run_id, item_run_id = snap.workflow_run_id, snap.item_run_id
    async with SessionLocal() as session:
        wf_row = await get_workflow(session, snap.workflow_id)
        if wf_row is None:
            branches = steps = None
        else:
            branches, steps = await get_workflow_parts(session, snap.workflow_id)
            workflow = runner._snapshot([wf_row])[0]
            branches, steps = runner._snapshot(branches), runner._snapshot(steps)
    if steps is None:
        await _fail_item(item_run_id, runner.DEFINITION_CHANGED)
        return
    main_line, branch_steps, fan_index, _before, after = runner._layout(steps)
    place = state.get("place")
    group = branch_steps.get(snap.branch_key, []) if place == "branch" else after
    index = runner._approval_index(group, snap.position)
    if (index is None or fan_index is None or place not in ("branch", "join")
            or not isinstance(state.get("item"), dict)):
        await _fail_item(item_run_id, runner.DEFINITION_CHANGED)
        return

    try:
        agent_rows = await runner._preflight(workflow, steps)
    except runner._WorkflowError as e:
        await _fail_item(item_run_id, str(e))
        return

    item = runner.WorkItem(**state["item"])
    fan = SimpleNamespace(
        agent_name=state.get("fan_agent") or main_line[fan_index].agent_name
    )
    position = {
        "place": place, "branch_key": snap.branch_key, "index": index,
        "sources": _continued_sources(snap, state),
        "done_sources": _sources(state.get("done_sources")),
    }
    # Approving many items at once runs no more of them side by side than
    # the workflow's `max_parallel_items`; a queued item stays `waiting`.
    async with _continuation_slots(workflow):
        async with SessionLocal() as session:
            await set_item_run_open(session, item_run_id, status="running")
        runner._cancel_reason.set({"timed_out": False})
        try:
            await runner._run_bounded(
                runner._drive_item(
                    run_id, item_run_id, item.id,
                    lambda: runner._run_item_rest(
                        run_id, workflow, branches, branch_steps, after,
                        agent_rows, item, item_run_id, fan, resume=position,
                    ),
                ),
                workflow.run_timeout_seconds,
            )
        except asyncio.TimeoutError:
            # _drive_item recorded the item `interrupted` (run timeout).
            logger.warning("Continuation of workflow run %s exceeded its %ss timeout",
                           run_id, workflow.run_timeout_seconds)


# ---------------------------------------------------------------------------
# Expiry, restart, shutdown: agents/workflow_approval_sweeps.py (re-exported
# here; imported last, since that module reads this one's names at call time).
# ---------------------------------------------------------------------------
from agents.workflow_approval_sweeps import (  # noqa: E402
    cancel_all,
    expire_due,
    finish_rejections,
    settle_waiting_runs,
    sweep_resuming_at_startup,
)

__all__ = [
    "AlreadyDecided", "ApprovalExpired", "ApprovalNotFound", "ApprovalPending",
    "ApprovalStepFailed", "DecisionNotForKind", "cancel_all", "check_note", "decide",
    "expire_due", "finish_rejections", "question_of", "render_text", "resume",
    "settle_run", "settle_waiting_runs", "sweep_resuming_at_startup", "wait_here",
]
