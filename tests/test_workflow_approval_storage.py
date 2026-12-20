"""The workflow approval step: its config, its placement rules and its table.

The runner, the routes and the UIs are later tasks; this suite holds the
step kind (``agents.step_kinds``), the save gate (``validate_workflow_parts``)
and the storage functions of ``workflow_approvals`` (``agents.db``).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

from agents import hana_hdi  # noqa: E402
from agents.db import (  # noqa: E402
    Base,
    SessionLocal,
    WorkflowApproval,
    WorkflowItemRun,
    create_workflow_approval,
    decide_workflow_approval,
    finish_workflow_approval_resume,
    get_workflow_approval,
    get_workflow_parts,
    init_db,
    item_succeeded_before,
    list_expired_workflow_approvals,
    list_resuming_workflow_approvals,
    list_workflow_approvals,
    run_has_open_approvals,
    upsert_agent,
    upsert_workflow,
    validate_workflow_parts,
)
from agents.step_kinds import (  # noqa: E402
    APPROVAL_KIND,
    DETERMINISTIC_KINDS,
    STEP_KINDS,
    ApprovalConfig,
    StepContext,
    approval_config,
    config_to_json,
    execute_step,
    parse_step_config,
    summarize_config,
    validate_step_config,
)

# --- the step kind ----------------------------------------------------------------------


def test_approval_is_a_step_kind_but_not_a_deterministic_one():
    assert APPROVAL_KIND == "approval"
    assert APPROVAL_KIND in STEP_KINDS
    assert APPROVAL_KIND not in DETERMINISTIC_KINDS
    assert "agent" not in DETERMINISTIC_KINDS
    assert set(DETERMINISTIC_KINDS) == {"condition", "transform", "http", "python"}


def test_approval_config_defaults_the_expiry_to_a_week():
    cfg = approval_config({"title": "Check the draft"})
    assert isinstance(cfg, ApprovalConfig)
    assert cfg.title == "Check the draft"
    assert cfg.expires_after_hours == 168


def test_approval_config_reads_json_text():
    cfg = approval_config(json.dumps({"title": "T", "expires_after_hours": 2}))
    assert (cfg.title, cfg.expires_after_hours) == ("T", 2)


@pytest.mark.parametrize("hours", [1, 720])
def test_approval_config_accepts_the_bounds(hours):
    cfg = approval_config({"title": "x" * 200, "expires_after_hours": hours})
    assert cfg.expires_after_hours == hours
    assert len(cfg.title) == 200


@pytest.mark.parametrize("bad", [0, 721, -1, True, "3", 2.0])
def test_approval_expiry_refused_without_echoing_the_value(bad):
    with pytest.raises(ValueError) as e:
        approval_config({"title": "T", "expires_after_hours": bad})
    msg = str(e.value)
    assert msg.startswith("expires_after_hours: "), msg
    rule = msg.removeprefix("expires_after_hours: ")
    assert repr(bad) not in rule and str(bad) not in rule.replace("720", ""), msg


@pytest.mark.parametrize("bad", [
    "", " leak-me", "leak-me ", "   ", "leak\nme", "leak\rme", "leak\x00me",
    "x" * 201, 5, None, ["leak-me"],
    # Unicode format characters: a bidi override, a zero-width space, a BOM.
    "leak\u202eme", "leak\u200bme", "leak\ufeffme",
])
def test_approval_title_refused_without_echoing_the_value(bad):
    with pytest.raises(ValueError) as e:
        approval_config({"title": bad})
    msg = str(e.value)
    assert msg.startswith("title: "), msg
    assert "leak" not in msg, msg


def test_approval_title_is_required():
    with pytest.raises(ValueError) as e:
        approval_config({})
    assert str(e.value).startswith("title: ")


def test_approval_config_refuses_an_extra_key_without_its_value():
    with pytest.raises(ValueError) as e:
        approval_config({"title": "T", "colour": "leak-me"})
    assert "leak-me" not in str(e.value)


def test_approval_config_refuses_a_config_that_is_no_object():
    with pytest.raises(ValueError) as e:
        approval_config(["leak-me"])
    assert "leak-me" not in str(e.value)


def test_the_generic_config_functions_know_the_kind():
    assert isinstance(parse_step_config("approval", {"title": "T"}), ApprovalConfig)
    validate_step_config("approval", {"title": "T"})
    with pytest.raises(ValueError):
        validate_step_config("approval", {"title": ""})
    stored = config_to_json("approval", {"title": "Go?", "expires_after_hours": 5})
    assert json.loads(stored) == {"title": "Go?", "expires_after_hours": 5}
    assert json.loads(config_to_json("approval", {"title": "Go?"})) == {
        "title": "Go?", "expires_after_hours": 168}
    assert summarize_config("approval", {"title": "Release the PO"}) == "Release the PO"
    assert summarize_config("approval", {"title": ""}) == "approval"


async def test_execute_step_refuses_an_approval_step():
    with pytest.raises(ValueError):
        await execute_step("approval", {"title": "T"}, StepContext(text="x"))


# --- placement rules ----------------------------------------------------------------------

KNOWN = {"reader", "drafter", "abap"}
READER = {"branch_key": None, "position": 1, "agent_name": "reader",
          "instructions": "triage", "fan_out": True, "step_timeout_seconds": 600}
DRAFTER = {"branch_key": None, "position": 2, "agent_name": "drafter",
           "instructions": "draft", "fan_out": False, "step_timeout_seconds": 600}
ABAP_BRANCH = {"key": "abap", "description": "ABAP dumps", "position": 1}
ABAP_STEP = {"branch_key": "abap", "position": 1, "agent_name": "abap",
             "instructions": "analyze", "fan_out": False, "step_timeout_seconds": 600}


def approval(position: int, branch_key: str | None = None, **extra) -> dict:
    return {"branch_key": branch_key, "position": position, "agent_name": "",
            "instructions": "", "fan_out": False, "step_timeout_seconds": 600,
            "kind": "approval", "config": {"title": "Check it"}, **extra}


def refusal(branches, steps) -> str | None:
    try:
        validate_workflow_parts(branches, steps, KNOWN, enabled=True)
    except ValueError as e:
        return str(e)
    return None


def test_an_approval_in_a_branch_is_accepted():
    assert refusal([ABAP_BRANCH], [READER, ABAP_STEP, approval(2, "abap")]) is None
    # First step of a branch: it approves the fan-out item and its output.
    assert refusal([ABAP_BRANCH], [READER, approval(1, "abap"),
                                   {**ABAP_STEP, "position": 2}]) is None


def test_an_approval_in_the_join_is_accepted():
    assert refusal([], [READER, DRAFTER, approval(3)]) is None


def test_an_approval_on_the_main_line_before_the_fan_out_is_accepted():
    steps = [{**READER, "fan_out": False}, approval(2), {**DRAFTER, "position": 3,
                                                         "fan_out": True}]
    assert refusal([], steps) is None


def test_an_approval_names_no_agent():
    # An agent name the registry does not know is not looked at.
    assert refusal([], [READER, approval(2, agent_name="nobody")]) is None


def test_an_approval_may_not_be_the_first_main_line_step():
    steps = [approval(1), {**READER, "position": 2}]
    msg = refusal([], steps)
    assert msg is not None and msg.startswith("Step 1 (approval) "), msg


def test_an_approval_may_not_be_the_fan_out_step():
    steps = [{**READER, "fan_out": False}, approval(2, fan_out=True)]
    msg = refusal([], steps)
    assert msg is not None and msg.startswith("Step 2 (approval) "), msg
    assert "fan-out" in msg


def test_an_approval_with_a_bad_config_is_refused_without_its_value():
    steps = [READER, approval(2, config={"title": "leak-me ", "colour": "leak-me"})]
    msg = refusal([], steps)
    assert msg is not None
    assert msg.startswith("Step 2 (approval) has an invalid config: "), msg
    assert "leak-me" not in msg


async def test_an_approval_step_is_stored_like_a_deterministic_step():
    await init_db()
    async with SessionLocal() as s:
        for n in ("reader", "drafter"):
            await upsert_agent(s, name=n, description=n, instructions=n,
                               mcp_servers=[{"url": "https://x.example.com/mcp",
                                             "auth_mode": "none"}])
        wf = await upsert_workflow(
            s, name=f"approval-store-{uuid.uuid4().hex[:8]}", description="d",
            enabled=True, branches=[],
            steps=[READER, DRAFTER,
                   approval(3, agent_name="ignored",
                            config={"title": "Ship?", "expires_after_hours": 4})],
        )
        _, steps = await get_workflow_parts(s, wf.id)
    step = {st.position: st for st in steps}[3]
    assert step.kind == "approval"
    assert step.agent_name == ""
    assert json.loads(step.config_json) == {"title": "Ship?", "expires_after_hours": 4}
    assert step.to_dict()["config"] == {"title": "Ship?", "expires_after_hours": 4}


# --- the table ----------------------------------------------------------------------------


def test_the_table_is_hana_schema_generation_16():
    # Generation 16 added the table; a later generation keeps it (the
    # current digest is pinned by tests/test_hana_hdi.py).
    assert hana_hdi.HANA_SCHEMA_GENERATION >= 16
    files = hana_hdi.artifacts(Base.metadata)
    assert any(p.endswith("workflow_approvals.hdbtable") for p in files)
    assert 16 in hana_hdi.load_history()


def test_the_model_columns():
    table = WorkflowApproval.__table__
    assert table.name == "workflow_approvals"
    cols = table.columns
    assert set(cols.keys()) == {
        "id", "workflow_run_id", "workflow_id", "item_run_id", "step_run_id",
        "branch_key", "position", "title", "text", "state_json", "status",
        "resume_status", "note", "decided_by", "decided_at", "created_at", "expires_at",
        # Generation 18 (the input step).
        "kind", "answer",
        # Generation 19 (the decider's name).
        "decided_by_name",
    }
    for name in ("item_run_id", "branch_key", "text", "state_json", "resume_status",
                 "note", "decided_by", "decided_at", "expires_at", "answer",
                 "decided_by_name"):
        assert cols[name].nullable, name
    # NOT NULL with a server default: HDI and _ensure_column add it to a
    # table that holds rows.
    assert not cols["kind"].nullable
    assert cols["kind"].server_default.arg == "approval"
    indexed = {next(iter(ix.columns)).name for ix in table.indexes}
    assert {"workflow_run_id", "workflow_id", "item_run_id", "status"} <= indexed
    assert all(ix.name and ix.name.startswith("ix_workflow_approvals_")
               for ix in table.indexes)


def _ids() -> dict:
    return {"workflow_run_id": str(uuid.uuid4()), "step_run_id": str(uuid.uuid4())}


async def _create(session, **kw) -> WorkflowApproval:
    args = {"workflow_id": 7, "position": 2, "title": "Check it",
            "text": "## From drafter\nhello", "state_json": '{"where": 1}',
            "expires_after_hours": 168, **_ids(), **kw}
    return await create_workflow_approval(session, **args)


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0), value
    return parsed


async def test_create_get_and_to_dict():
    await init_db()
    async with SessionLocal() as s:
        row = await _create(s, item_run_id="item-1", branch_key="abap",
                            expires_after_hours=3)
        approval_id = row.id
    async with SessionLocal() as s:
        row = await get_workflow_approval(s, approval_id)
        assert row is not None
        plain = row.to_dict()
        full = row.to_dict(with_text=True)
        assert await get_workflow_approval(s, "no-such-id") is None
    assert len(approval_id) == 36
    assert plain["status"] == "waiting" and plain["resume_status"] is None
    assert plain["item_run_id"] == "item-1" and plain["branch_key"] == "abap"
    assert plain["title"] == "Check it" and plain["position"] == 2
    assert plain["workflow_id"] == 7
    for hidden in ("text", "note", "state_json"):
        assert hidden not in plain
    assert full["text"] == "## From drafter\nhello" and full["note"] is None
    assert "state_json" not in full
    created = _parse(plain["created_at"])
    expires = _parse(plain["expires_at"])
    assert abs((expires - created) - timedelta(hours=3)) < timedelta(seconds=1)
    assert plain["decided_at"] is None and plain["decided_by"] is None


async def test_an_approval_without_expiry_has_none():
    await init_db()
    async with SessionLocal() as s:
        row = await _create(s, expires_after_hours=None)
        assert row.to_dict()["expires_at"] is None


async def test_approve_once_then_no_second_decision():
    await init_db()
    async with SessionLocal() as s:
        approval_id = (await _create(s)).id
    async with SessionLocal() as s:
        won = await decide_workflow_approval(s, approval_id, decision="approved",
                                             decided_by="admin@example.com", note="ok")
    async with SessionLocal() as s:
        again = await decide_workflow_approval(s, approval_id, decision="rejected",
                                               decided_by="other@example.com", note="no")
    async with SessionLocal() as s:
        row = (await get_workflow_approval(s, approval_id)).to_dict(with_text=True)
    assert won is True and again is False
    assert row["status"] == "approved"
    assert row["resume_status"] == "running"
    assert row["decided_by"] == "admin@example.com"
    assert row["note"] == "ok"
    _parse(row["decided_at"])


async def test_reject_and_expire_do_not_resume():
    await init_db()
    async with SessionLocal() as s:
        rejected = (await _create(s)).id
        expired = (await _create(s)).id
    async with SessionLocal() as s:
        assert await decide_workflow_approval(s, rejected, decision="rejected",
                                              decided_by="a@example.com", note=None)
        assert await decide_workflow_approval(s, expired, decision="expired",
                                              decided_by=None, note=None)
    async with SessionLocal() as s:
        r = (await get_workflow_approval(s, rejected)).to_dict()
        x = (await get_workflow_approval(s, expired)).to_dict()
    assert (r["status"], r["resume_status"]) == ("rejected", None)
    assert (x["status"], x["resume_status"], x["decided_by"]) == ("expired", None, None)


async def test_decide_accepts_the_verbs_of_the_route():
    await init_db()
    async with SessionLocal() as s:
        a = (await _create(s)).id
        b = (await _create(s)).id
    async with SessionLocal() as s:
        assert await decide_workflow_approval(s, a, decision="approve",
                                              decided_by="x", note=None)
        assert await decide_workflow_approval(s, b, decision="reject",
                                              decided_by="x", note=None)
        assert (await get_workflow_approval(s, a)).status == "approved"
        assert (await get_workflow_approval(s, b)).status == "rejected"


@pytest.mark.parametrize("bad", ["waiting", "", "APPROVED", None])
async def test_decide_refuses_an_unknown_decision(bad):
    await init_db()
    async with SessionLocal() as s:
        approval_id = (await _create(s)).id
        with pytest.raises(ValueError):
            await decide_workflow_approval(s, approval_id, decision=bad,
                                           decided_by="x", note=None)
        assert (await get_workflow_approval(s, approval_id)).status == "waiting"


async def test_decide_an_unknown_id_is_false():
    await init_db()
    async with SessionLocal() as s:
        assert await decide_workflow_approval(s, "nope", decision="approved",
                                              decided_by="x", note=None) is False


async def test_two_decisions_at_once_one_wins():
    await init_db()
    async with SessionLocal() as s:
        approval_id = (await _create(s)).id

    async def decide(decision: str) -> bool:
        async with SessionLocal() as s:
            return await decide_workflow_approval(s, approval_id, decision=decision,
                                                  decided_by=decision, note=None)

    results = await asyncio.gather(decide("approved"), decide("rejected"))
    assert sorted(results) == [False, True]
    async with SessionLocal() as s:
        row = await get_workflow_approval(s, approval_id)
    winner = "approved" if results[0] else "rejected"
    assert row.status == winner and row.decided_by == winner


async def test_finish_resume_once_and_list_resuming():
    await init_db()
    async with SessionLocal() as s:
        approval_id = (await _create(s)).id
        await decide_workflow_approval(s, approval_id, decision="approved",
                                       decided_by="x", note=None)
    async with SessionLocal() as s:
        resuming = [r.id for r in await list_resuming_workflow_approvals(s)]
        assert approval_id in resuming
        assert await finish_workflow_approval_resume(s, approval_id) is True
        assert await finish_workflow_approval_resume(s, approval_id) is False
    async with SessionLocal() as s:
        row = await get_workflow_approval(s, approval_id)
        resuming = [r.id for r in await list_resuming_workflow_approvals(s)]
    assert row.resume_status == "finished" and row.status == "approved"
    assert approval_id not in resuming


async def test_finish_resume_needs_a_running_continuation():
    await init_db()
    async with SessionLocal() as s:
        approval_id = (await _create(s)).id
        assert await finish_workflow_approval_resume(s, approval_id) is False
        assert (await get_workflow_approval(s, approval_id)).resume_status is None


async def test_list_expired():
    await init_db()
    now = datetime.now(timezone.utc)
    async with SessionLocal() as s:
        due = (await _create(s, expires_after_hours=1)).id
        later = (await _create(s, expires_after_hours=5)).id
        never = (await _create(s, expires_after_hours=None)).id
        decided = (await _create(s, expires_after_hours=1)).id
        await decide_workflow_approval(s, decided, decision="rejected",
                                       decided_by="x", note=None)
    async with SessionLocal() as s:
        expired = {r.id for r in await list_expired_workflow_approvals(
            s, now + timedelta(hours=2))}
        nothing_yet = {r.id for r in await list_expired_workflow_approvals(s, now)}
    assert due in expired
    assert later not in expired and never not in expired and decided not in expired
    assert due not in nothing_yet


async def test_list_filters_and_orders_newest_first():
    await init_db()
    async with SessionLocal() as s:
        ids = _ids()
        first = (await _create(s, **ids)).id
        await asyncio.sleep(0.01)
        second = (await _create(s, workflow_run_id=ids["workflow_run_id"],
                                step_run_id=str(uuid.uuid4()))).id
        other_run = (await _create(s)).id
        await decide_workflow_approval(s, first, decision="rejected",
                                       decided_by="x", note=None)
    async with SessionLocal() as s:
        of_run = [r.id for r in await list_workflow_approvals(
            s, run_id=ids["workflow_run_id"])]
        waiting_of_run = [r.id for r in await list_workflow_approvals(
            s, status="waiting", run_id=ids["workflow_run_id"])]
        waiting = [r.id for r in await list_workflow_approvals(s, status="waiting")]
        one = await list_workflow_approvals(s, limit=1)
    assert of_run == [second, first]
    assert waiting_of_run == [second]
    assert other_run in waiting and first not in waiting
    assert len(one) == 1


async def test_run_has_open_approvals():
    await init_db()
    async with SessionLocal() as s:
        waiting_run = _ids()
        await _create(s, **waiting_run)
        resuming_run = _ids()
        resuming = (await _create(s, **resuming_run)).id
        await decide_workflow_approval(s, resuming, decision="approved",
                                       decided_by="x", note=None)
        done_run = _ids()
        done = (await _create(s, **done_run)).id
        await decide_workflow_approval(s, done, decision="approved",
                                       decided_by="x", note=None)
        await finish_workflow_approval_resume(s, done)
        rejected_run = _ids()
        rejected = (await _create(s, **rejected_run)).id
        await decide_workflow_approval(s, rejected, decision="rejected",
                                       decided_by="x", note=None)
    async with SessionLocal() as s:
        assert await run_has_open_approvals(s, waiting_run["workflow_run_id"])
        assert await run_has_open_approvals(s, resuming_run["workflow_run_id"])
        assert not await run_has_open_approvals(s, done_run["workflow_run_id"])
        assert not await run_has_open_approvals(s, rejected_run["workflow_run_id"])
        assert not await run_has_open_approvals(s, str(uuid.uuid4()))


# --- the seen rule ------------------------------------------------------------------------


@pytest.mark.parametrize("status,seen", [
    ("success", True), ("waiting", True), ("rejected", True),
    ("failed", False), ("running", False), ("skipped", False),
    ("interrupted", False),
])
async def test_an_item_that_waits_or_was_rejected_counts_as_seen(status, seen):
    await init_db()
    workflow_id = 900_000 + abs(hash(status)) % 1000
    key = f"item-{uuid.uuid4().hex}"
    async with SessionLocal() as s:
        s.add(WorkflowItemRun(id=str(uuid.uuid4()), workflow_run_id=str(uuid.uuid4()),
                              workflow_id=workflow_id, item_key=key, title="t",
                              status=status))
        await s.commit()
        assert await item_succeeded_before(
            s, workflow_id=workflow_id, item_key=key) is seen
