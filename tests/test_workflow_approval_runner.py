"""Approval steps in a running workflow: wait, decide, resume, settle.

The runner side of the step kind ``approval`` (``agents/workflow_approvals.py``
and its hooks in ``agents/workflow_runner.py``): an item (branch or join) or
the main line waits, the run settles ``waiting``, a decision rejects or
continues, the continuation runs as the agents' run-as principal and never
with the deciding admin's token, and the run settles again from its item
rows. Expiry, the startup sweep and the shutdown cancel close what a clock or
a restart leaves.

The fakes follow tests/test_workflow_token_usage.py: a built specialist is a
``FakeAgent`` that records its prompt and the identity bound around it.

Run:  .venv/Scripts/python -m pytest tests/test_workflow_approval_runner.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

import agents.workflow_runner as wr  # noqa: E402
from agents import job_runner  # noqa: E402
from agents import workflow_approvals as approvals  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    SessionLocal,
    Workflow,
    WorkflowApproval,
    WorkflowBranch,
    WorkflowItemRun,
    WorkflowRun,
    WorkflowStep,
    WorkflowStepRun,
    create_item_run,
    create_step_run,
    decide_workflow_approval,
    get_workflow_by_name,
    get_workflow_run,
    init_db,
    interrupt_open_parts,
    item_succeeded_before,
    list_item_runs,
    list_step_runs,
    list_workflow_approvals,
    set_item_run_open,
    set_step_run_waiting,
    upsert_agent,
    upsert_workflow,
)
from agents.registry import BuildResult, registry  # noqa: E402

SERVERS = [{"url": "https://x.example.com/mcp", "auth_mode": "none"}]
PRINCIPAL = "svc@example.com"
BILLING = {"key": "billing", "description": "b", "position": 1}
LEGAL = {"key": "legal", "description": "l", "position": 2}


class FakeResult:
    def __init__(self, output):
        self.output = output


class FakeAgent:
    """A built specialist: answers scripted outputs, records what it saw."""

    def __init__(self, name, answers=None, *, items=None, hold: asyncio.Event | None = None):
        self.name = name
        self.answers = list(answers or [])
        self.items = items
        self.hold = hold
        self.started = asyncio.Event()
        self.prompts: list[str] = []
        self.jwts: list[str | None] = []
        self.principals: list[str | None] = []

    async def run(self, prompt, **kwargs):
        self.prompts.append(prompt)
        self.jwts.append(current_jwt.get())
        self.principals.append(current_principal.get())
        if self.hold is not None:
            self.started.set()
            await self.hold.wait()
        if self.items is not None:
            return FakeResult(list(self.items))
        return FakeResult(self.answers.pop(0) if self.answers else f"{self.name}-out")


def install(*agents: FakeAgent) -> dict[str, FakeAgent]:
    mapping = {a.name: a for a in agents}
    registry._build = BuildResult(
        orchestrator=None, specialists=dict(mapping), mcp_clients=[], configs=[]
    )
    return mapping


def items(*specs) -> list[wr.WorkItem]:
    return [wr.WorkItem(id=i, title=i, branches=list(b), text=f"text of {i}")
            for i, b in specs]


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.example.com")
    monkeypatch.setattr(job_runner, "FINALIZE_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(wr, "FINALIZE_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(job_runner, "_has_usable_credentials",
                        lambda agent, principal=None: asyncio.sleep(0, result=True),
                        raising=False)
    saved = registry._build
    await init_db()
    async with SessionLocal() as s:
        for model in (WorkflowApproval, WorkflowStepRun, WorkflowItemRun, WorkflowRun,
                      WorkflowStep, WorkflowBranch, Workflow, AgentConfig):
            await s.execute(delete(model))
        await s.commit()
        for n in ("first", "second", "reader", "brancher", "lawyer"):
            await upsert_agent(s, name=n, description=n, instructions=n,
                               mcp_servers=SERVERS, run_as_principal=PRINCIPAL)
    yield
    await drain()
    registry._build = saved


def step(position, kind="agent", agent="", branch=None, config=None, **over):
    base = {"branch_key": branch, "position": position, "agent_name": agent,
            "instructions": f"do step {position}", "fan_out": False,
            "step_timeout_seconds": 60, "kind": kind, "config": config or {}}
    base.update(over)
    return base


def approval(position, branch=None, title="Check it", hours=168):
    return step(position, kind="approval", branch=branch,
                config={"title": title, "expires_after_hours": hours})


def without_approvals(flow):
    """The same flow with its approval steps left out, renumbered."""
    out, next_position = [], {}
    for s in sorted(flow, key=lambda s: (s["branch_key"] or "", s["position"])):
        if s["kind"] == "approval":
            continue
        key = s["branch_key"]
        next_position[key] = next_position.get(key, 0) + 1
        out.append({**s, "position": next_position[key]})
    return out


async def save(name, steps, branches=(), *, skip_seen=False):
    async with SessionLocal() as s:
        await upsert_workflow(s, name=name, description="d", enabled=True,
                              branches=list(branches), skip_seen_items=skip_seen,
                              steps=steps)
        return await get_workflow_by_name(s, name)


async def drain() -> None:
    for _ in range(50):
        pending = [t for t in (*wr._tasks, *approvals._tasks) if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


async def run_workflow(name, steps, branches=(), *, skip_seen=False) -> str:
    wf = await save(name, steps, branches, skip_seen=skip_seen)
    run_id = await wr.start_workflow_run(wf, trigger="manual")
    await drain()
    return run_id


async def run_again(name) -> str:
    async with SessionLocal() as s:
        wf = await get_workflow_by_name(s, name)
    run_id = await wr.start_workflow_run(wf, trigger="manual")
    await drain()
    return run_id


async def run_row(run_id):
    async with SessionLocal() as s:
        return await get_workflow_run(s, run_id)


async def item_rows(run_id):
    async with SessionLocal() as s:
        return {i.item_key: i for i in await list_item_runs(s, run_id)}


async def step_rows(run_id):
    async with SessionLocal() as s:
        return await list_step_runs(s, run_id)


async def approval_rows(run_id, status=None):
    async with SessionLocal() as s:
        return list(reversed(await list_workflow_approvals(s, run_id=run_id, status=status)))


async def decide(approval_id, decision="approve", principal="admin@example.com"):
    answer = await approvals.decide(approval_id, decision, principal)
    await drain()
    return answer


# A fan-out reader, a join agent and one branch with an approval in the middle.
def branch_flow():
    return [
        step(1, agent="reader", fan_out=True),
        step(2, agent="second"),
        step(1, agent="brancher", branch="billing"),
        approval(2, branch="billing"),
        step(3, agent="first", branch="billing"),
    ]


# ---------------------------------------------------------------------------
# A workflow without an approval step
# ---------------------------------------------------------------------------
async def test_a_workflow_without_approval_steps_keeps_its_exact_summary():
    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", []))),
            FakeAgent("second"), FakeAgent("brancher"))
    run_id = await run_workflow("plain", [
        step(1, agent="reader", fan_out=True), step(2, agent="second"),
        step(1, agent="brancher", branch="billing"),
    ], branches=[BILLING])
    run = await run_row(run_id)
    assert run.status == "success"
    assert run.summary == "2 item(s): 2 succeeded, 0 failed, 0 skipped."
    assert await approval_rows(run_id) == []


# ---------------------------------------------------------------------------
# In a branch
# ---------------------------------------------------------------------------
async def test_a_branch_approval_waits_while_the_other_items_finish():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", []))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("branchwait", branch_flow(), branches=[BILLING])

    run = await run_row(run_id)
    assert run.status == "waiting"
    assert run.finished_at is not None
    assert run.summary == "2 item(s): 1 succeeded, 0 failed, 0 skipped, 1 waiting for approval."
    rows = await item_rows(run_id)
    assert rows["m1"].status == "waiting" and rows["m1"].finished_at is None
    assert rows["m2"].status == "success"
    assert fakes["first"].prompts == []
    (only,) = await approval_rows(run_id)
    assert only.status == "waiting" and only.item_run_id == rows["m1"].id
    assert only.title == "Check it" and only.branch_key == "billing" and only.position == 2
    assert only.text == "## From brancher\nbrancher-out"
    assert only.expires_at is not None
    state = json.loads(only.state_json)
    assert state["place"] == "branch" and state["sources"] == [["brancher", "brancher-out"]]
    assert state["item"]["id"] == "m1" and state["fan_agent"] == "reader"
    (waiting_step,) = [s for s in await step_rows(run_id) if s.agent_name == "approval"]
    assert waiting_step.status == "waiting" and waiting_step.finished_at is None
    assert waiting_step.id == only.step_run_id


async def test_approving_a_branch_runs_the_rest_and_the_run_settles_success():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", []))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("branchok", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)

    answer = await decide(only.id)
    assert answer["status"] == "approved" and answer["decided_by"] == "admin@example.com"

    assert len(fakes["first"].prompts) == 1
    assert "brancher-out" in fakes["first"].prompts[0]
    # The join ran once per item, the second time with the branch's output.
    assert len(fakes["second"].prompts) == 2
    assert "## From first" in fakes["second"].prompts[1]
    rows = await item_rows(run_id)
    assert rows["m1"].status == "success" and rows["m1"].finished_at is not None
    run = await run_row(run_id)
    assert run.status == "success"
    assert run.summary == "2 item(s): 2 succeeded, 0 failed, 0 skipped."
    assert (run.items_total, run.items_succeeded) == (2, 2)
    (approved,) = await approval_rows(run_id)
    assert approved.status == "approved" and approved.resume_status == "finished"
    (approval_step,) = [s for s in await step_rows(run_id) if s.agent_name == "approval"]
    assert approval_step.status == "success"
    assert approval_step.output == "## From brancher\nbrancher-out"


async def test_the_resumed_step_sees_the_same_sources_as_without_the_approval():
    with_it = install(FakeAgent("reader", items=items(("m1", ["billing", "legal"]))),
                      FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"),
                      FakeAgent("lawyer"))
    flow = branch_flow() + [step(1, agent="lawyer", branch="legal")]
    run_id = await run_workflow("same-a", flow, branches=[BILLING, LEGAL])
    (only,) = await approval_rows(run_id)
    await decide(only.id)

    without = install(FakeAgent("reader", items=items(("m1", ["billing", "legal"]))),
                      FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"),
                      FakeAgent("lawyer"))
    plain = without_approvals(flow)
    other = await run_workflow("same-b", plain, branches=[BILLING, LEGAL])
    assert (await run_row(other)).status == "success"

    for name in ("first", "lawyer", "second"):
        assert with_it[name].prompts == without[name].prompts, name
    assert (await run_row(run_id)).status == "success"


async def test_a_rejected_branch_skips_the_rest_and_the_run_counts_it():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("branchno", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)

    answer = await decide(only.id, "reject")
    assert answer["status"] == "rejected"

    assert fakes["first"].prompts == [] and fakes["second"].prompts == []
    rows = await item_rows(run_id)
    assert rows["m1"].status == "rejected" and rows["m1"].finished_at is not None
    by_place = {(s.branch_key, s.position): s for s in await step_rows(run_id)}
    assert by_place[("billing", 2)].status == "rejected"
    assert by_place[("billing", 3)].status == "skipped"
    assert by_place[(None, 2)].status == "skipped"
    run = await run_row(run_id)
    assert run.status == "success"
    assert run.summary == "1 item(s): 0 succeeded, 0 failed, 1 skipped, 1 rejected."
    assert run.items_skipped == 1
    assert (await approval_rows(run_id))[0].resume_status is None


async def test_two_approvals_in_one_branch_wait_one_after_the_other():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("twice", [
        step(1, agent="reader", fan_out=True),
        step(1, agent="brancher", branch="billing"),
        approval(2, branch="billing", title="One"),
        step(3, agent="first", branch="billing"),
        approval(4, branch="billing", title="Two"),
        step(5, agent="second", branch="billing"),
    ], branches=[BILLING])
    (one,) = await approval_rows(run_id)
    await decide(one.id)

    assert len(fakes["first"].prompts) == 1 and fakes["second"].prompts == []
    assert (await run_row(run_id)).status == "waiting"
    assert (await item_rows(run_id))["m1"].status == "waiting"
    one, two = await approval_rows(run_id)
    assert (one.status, one.resume_status) == ("approved", "finished")
    assert two.status == "waiting" and two.title == "Two"
    assert two.text == "## From first\nfirst-out"

    await decide(two.id)
    assert len(fakes["second"].prompts) == 1
    assert "first-out" in fakes["second"].prompts[0]
    assert (await run_row(run_id)).status == "success"


# ---------------------------------------------------------------------------
# In the join
# ---------------------------------------------------------------------------
async def test_a_join_approval_waits_and_approve_runs_the_rest_of_the_join():
    fakes = install(FakeAgent("reader", items=items(("m1", []))),
                    FakeAgent("second"), FakeAgent("first"))
    run_id = await run_workflow("join", [
        step(1, agent="reader", fan_out=True),
        step(2, agent="second"),
        approval(3),
        step(4, agent="first"),
    ])
    (only,) = await approval_rows(run_id)
    assert json.loads(only.state_json)["place"] == "join"
    assert only.item_run_id is not None and only.branch_key is None
    assert (await run_row(run_id)).status == "waiting"
    assert fakes["first"].prompts == []

    await decide(only.id)
    assert len(fakes["first"].prompts) == 1 and "second-out" in fakes["first"].prompts[0]
    assert (await item_rows(run_id))["m1"].status == "success"
    run = await run_row(run_id)
    assert run.status == "success" and run.summary == "1 item(s): 1 succeeded, 0 failed, 0 skipped."


async def test_a_rejected_join_approval_skips_the_rest_of_the_join():
    fakes = install(FakeAgent("reader", items=items(("m1", []))),
                    FakeAgent("second"), FakeAgent("first"))
    run_id = await run_workflow("joinno", [
        step(1, agent="reader", fan_out=True), approval(2), step(3, agent="first"),
    ])
    (only,) = await approval_rows(run_id)
    await decide(only.id, "reject")
    assert fakes["first"].prompts == []
    by_pos = {s.position: s for s in await step_rows(run_id) if s.item_run_id}
    assert by_pos[2].status == "rejected" and by_pos[3].status == "skipped"
    assert (await item_rows(run_id))["m1"].status == "rejected"


# ---------------------------------------------------------------------------
# On the main line
# ---------------------------------------------------------------------------
def main_flow():
    return [
        step(1, agent="first"),
        approval(2, title="Go on?"),
        step(3, agent="reader", fan_out=True),
        step(1, agent="brancher", branch="billing"),
    ]


async def test_a_main_line_approval_stops_the_run_and_approve_runs_everything_after():
    fakes = install(FakeAgent("first"), FakeAgent("brancher"),
                    FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", ["billing"]))))
    run_id = await run_workflow("main", main_flow(), branches=[BILLING])
    run = await run_row(run_id)
    assert run.status == "waiting" and run.summary == "Waiting for approval at step 2."
    assert await item_rows(run_id) == {}
    assert fakes["reader"].prompts == []
    (only,) = await approval_rows(run_id)
    assert only.item_run_id is None and json.loads(only.state_json)["place"] == "main"

    await decide(only.id)
    assert len(fakes["reader"].prompts) == 1 and "first-out" in fakes["reader"].prompts[0]
    assert len(fakes["brancher"].prompts) == 2
    run = await run_row(run_id)
    assert run.status == "success" and run.summary == "2 item(s): 2 succeeded, 0 failed, 0 skipped."
    assert (await approval_rows(run_id))[0].resume_status == "finished"


async def test_the_main_line_after_an_approval_sees_what_it_would_have_seen():
    a = install(FakeAgent("first"), FakeAgent("brancher"),
                FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("main-a", main_flow(), branches=[BILLING])
    await decide((await approval_rows(run_id))[0].id)
    b = install(FakeAgent("first"), FakeAgent("brancher"),
                FakeAgent("reader", items=items(("m1", ["billing"]))))
    await run_workflow("main-b", without_approvals(main_flow()),
                       branches=[BILLING])
    assert a["reader"].prompts == b["reader"].prompts
    assert a["brancher"].prompts == b["brancher"].prompts


async def test_a_rejected_main_line_approval_ends_the_run_rejected():
    fakes = install(FakeAgent("first"), FakeAgent("brancher"),
                    FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("mainno", main_flow(), branches=[BILLING])
    await decide((await approval_rows(run_id))[0].id, "reject")
    assert fakes["reader"].prompts == []
    run = await run_row(run_id)
    assert run.status == "rejected" and run.summary == "Step 2 (approval) was rejected."
    by_pos = {s.position: s for s in await step_rows(run_id) if s.branch_key is None}
    assert by_pos[2].status == "rejected" and by_pos[3].status == "skipped"


async def test_a_second_main_line_approval_waits_again():
    fakes = install(FakeAgent("first"), FakeAgent("second"))
    run_id = await run_workflow("mainmain", [
        step(1, agent="first"), approval(2), step(3, agent="second"), approval(4),
    ])
    await decide((await approval_rows(run_id))[0].id)
    assert len(fakes["second"].prompts) == 1
    run = await run_row(run_id)
    assert run.status == "waiting" and run.summary == "Waiting for approval at step 4."
    await decide((await approval_rows(run_id, status="waiting"))[0].id)
    run = await run_row(run_id)
    assert run.status == "success" and run.summary == "Completed."


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------
async def test_a_second_decision_is_refused_and_nothing_runs_twice():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("dup", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    await decide(only.id)
    with pytest.raises(approvals.AlreadyDecided):
        await decide(only.id)
    with pytest.raises(approvals.AlreadyDecided):
        await decide(only.id, "reject")
    assert len(fakes["first"].prompts) == 1
    assert (await approval_rows(run_id))[0].status == "approved"


async def test_two_decisions_at_once_leave_exactly_one():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("race", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    results = await asyncio.gather(
        approvals.decide(only.id, "approve", "a@example.com"),
        approvals.decide(only.id, "reject", "b@example.com"),
        return_exceptions=True,
    )
    await drain()
    assert sum(isinstance(r, approvals.AlreadyDecided) for r in results) == 1
    assert len(fakes["first"].prompts) in (0, 1)
    assert (await run_row(run_id)).status == "success"


async def test_decide_refuses_an_unknown_id_and_an_unknown_decision():
    with pytest.raises(approvals.ApprovalNotFound):
        await approvals.decide("no-such-id", "approve", "a@example.com")
    with pytest.raises(ValueError, match="decision"):
        await approvals.decide("no-such-id", "maybe", "a@example.com")


async def test_the_continuation_binds_no_jwt_and_runs_as_the_run_as_principal():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("identity", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    jwt_token = current_jwt.set("admin.jwt.value")
    principal_token = current_principal.set("admin@example.com")
    try:
        await approvals.decide(only.id, "approve", "admin@example.com")
    finally:
        current_jwt.reset(jwt_token)
        current_principal.reset(principal_token)
    await drain()
    assert fakes["first"].jwts == [None]
    assert fakes["first"].principals == [PRINCIPAL]
    assert fakes["second"].jwts == [None]
    assert fakes["second"].principals == [PRINCIPAL]


async def test_a_main_line_continuation_binds_no_jwt_either():
    fakes = install(FakeAgent("first"), FakeAgent("brancher"),
                    FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("identity-main", main_flow(), branches=[BILLING])
    jwt_token = current_jwt.set("admin.jwt.value")
    try:
        await approvals.decide((await approval_rows(run_id))[0].id, "approve", "a@x.example")
    finally:
        current_jwt.reset(jwt_token)
    await drain()
    assert fakes["reader"].jwts == [None] and fakes["reader"].principals == [PRINCIPAL]
    assert fakes["brancher"].jwts == [None]


# ---------------------------------------------------------------------------
# Expiry
# ---------------------------------------------------------------------------
async def test_expire_due_rejects_what_is_past_its_expiry_as_expired():
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    flow = branch_flow()
    flow[3] = approval(2, branch="billing", hours=1)
    run_id = await run_workflow("expiry", flow, branches=[BILLING])
    assert await approvals.expire_due() == 0
    now = datetime.now(timezone.utc) + timedelta(hours=2)
    assert await approvals.expire_due(now) == 1
    await drain()
    (only,) = await approval_rows(run_id)
    assert only.status == "expired" and only.decided_by is None
    assert (await item_rows(run_id))["m1"].status == "rejected"
    (approval_step,) = [s for s in await step_rows(run_id) if s.agent_name == "approval"]
    assert approval_step.status == "rejected" and approval_step.error == approvals.EXPIRED_STEP_TEXT
    run = await run_row(run_id)
    assert run.status == "success" and "1 rejected" in run.summary
    assert await approvals.expire_due(now) == 0


async def test_an_expired_main_line_approval_ends_the_run_rejected():
    install(FakeAgent("first"), FakeAgent("brancher"),
            FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("expiry-main", main_flow(), branches=[BILLING])
    assert await approvals.expire_due(datetime.now(timezone.utc) + timedelta(days=8)) == 1
    run = await run_row(run_id)
    assert run.status == "rejected"
    assert run.summary == "Step 2 (approval) expired before a decision."


# ---------------------------------------------------------------------------
# Restart and shutdown
# ---------------------------------------------------------------------------
async def test_the_startup_sweep_closes_a_continuation_a_restart_cut_off():
    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", []))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("restart", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    # The decision was stored and the continuation had started (item running,
    # a step in flight) when the process died.
    async with SessionLocal() as s:
        assert await decide_workflow_approval(s, only.id, decision="approve",
                                              decided_by="a@example.com", note=None)
        await set_item_run_open(s, only.item_run_id, status="running")
        await create_step_run(s, run_id=run_id, item_run_id=only.item_run_id,
                              branch_key="billing", position=3, agent_name="first")

    assert await approvals.sweep_resuming_at_startup() == 1
    (swept,) = await approval_rows(run_id)
    assert swept.resume_status == "finished"
    rows = await item_rows(run_id)
    assert rows["m1"].status == "interrupted" and rows["m1"].error == approvals.RESTART_TEXT
    in_flight = [s for s in await step_rows(run_id) if s.position == 3]
    assert [s.status for s in in_flight] == ["interrupted"]
    run = await run_row(run_id)
    assert run.status == "partial"
    assert run.summary == "2 item(s): 1 succeeded, 1 failed, 0 skipped."
    assert await approvals.sweep_resuming_at_startup() == 0


async def test_the_startup_sweep_interrupts_a_main_line_continuation():
    install(FakeAgent("first"), FakeAgent("brancher"),
            FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("restart-main", main_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    async with SessionLocal() as s:
        await decide_workflow_approval(s, only.id, decision="approve",
                                       decided_by="a@example.com", note=None)
    assert await approvals.sweep_resuming_at_startup() == 1
    run = await run_row(run_id)
    assert run.status == "interrupted" and run.error == approvals.RESTART_RUN_TEXT


async def test_the_startup_sweep_leaves_a_run_that_only_waits_alone():
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("only-waits", branch_flow(), branches=[BILLING])
    assert await approvals.sweep_resuming_at_startup() == 0
    assert (await run_row(run_id)).status == "waiting"
    assert (await item_rows(run_id))["m1"].status == "waiting"


async def test_shutdown_cancels_a_continuation_and_the_item_is_interrupted():
    hold = asyncio.Event()
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"),
                    FakeAgent("first", hold=hold))
    run_id = await run_workflow("shutdown", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    await approvals.decide(only.id, "approve", "a@example.com")
    await asyncio.wait_for(fakes["first"].started.wait(), 5)
    await approvals.cancel_all()
    rows = await item_rows(run_id)
    assert rows["m1"].status == "interrupted"
    assert rows["m1"].error == "Cancelled (app shutting down)."
    (closed,) = await approval_rows(run_id)
    assert closed.resume_status == "finished"
    assert (await run_row(run_id)).status == "failed"


# ---------------------------------------------------------------------------
# The definition changed while waiting
# ---------------------------------------------------------------------------
async def test_a_changed_definition_fails_the_item():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("changed", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    changed = branch_flow()
    changed[3] = step(2, agent="first", branch="billing")
    await save("changed", changed, [BILLING])

    await decide(only.id)
    assert fakes["first"].prompts == []
    m1 = (await item_rows(run_id))["m1"]
    assert m1.status == "failed" and m1.error == wr.DEFINITION_CHANGED
    run = await run_row(run_id)
    assert run.status == "failed" and (await approval_rows(run_id))[0].resume_status == "finished"


async def test_a_changed_definition_fails_a_main_line_continuation():
    fakes = install(FakeAgent("first"), FakeAgent("brancher"),
                    FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("changed-main", main_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    await save("changed-main", without_approvals(main_flow()),
               [BILLING])
    await decide(only.id)
    assert fakes["reader"].prompts == []
    run = await run_row(run_id)
    assert run.status == "failed" and run.error == wr.DEFINITION_CHANGED


async def test_a_preflight_refusal_on_resume_fails_the_item(monkeypatch):
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("preflight", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    async with SessionLocal() as s:
        await upsert_agent(s, name="first", description="first", instructions="first",
                           mcp_servers=SERVERS, run_as_principal=PRINCIPAL, enabled=False)
    await decide(only.id)
    assert fakes["first"].prompts == []
    m1 = (await item_rows(run_id))["m1"]
    assert m1.status == "failed" and "'first'" in (m1.error or "")


async def test_an_approval_step_whose_stored_config_does_not_validate_fails_the_run():
    install(FakeAgent("first"))
    wf = await save("badcfg", [step(1, agent="first"), approval(2)])
    async with SessionLocal() as s:
        await s.execute(update(WorkflowStep).where(WorkflowStep.workflow_id == wf.id,
                                                   WorkflowStep.position == 2)
                        .values(config_json='{"title": ""}'))
        await s.commit()
    run_id = await run_again("badcfg")
    run = await run_row(run_id)
    assert run.status == "failed"
    assert run.error.startswith("Step 2 (approval) has an invalid config: title")
    assert await approval_rows(run_id) == []


# ---------------------------------------------------------------------------
# The seen rule
# ---------------------------------------------------------------------------
async def test_a_waiting_and_a_rejected_item_count_as_seen():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    first_run = await run_workflow("seen", branch_flow(), branches=[BILLING], skip_seen=True)
    assert (await item_rows(first_run))["m1"].status == "waiting"

    # A later run may start while the first one waits; it does not run m1 again.
    second_run = await run_again("seen")
    assert (await item_rows(second_run))["m1"].status == "skipped"
    assert (await run_row(second_run)).status == "success"
    assert len(fakes["brancher"].prompts) == 1

    await decide((await approval_rows(first_run))[0].id, "reject")
    third_run = await run_again("seen")
    assert (await item_rows(third_run))["m1"].status == "skipped"
    assert len(fakes["brancher"].prompts) == 1


# ---------------------------------------------------------------------------
# Pieces
# ---------------------------------------------------------------------------
def test_the_approval_text_is_cut_with_a_marker():
    assert approvals.render_text([("a", " x "), ("b", None)]) == "## From a\nx\n\n## From b\n"
    long = approvals.render_text([("a", "y" * 70_000)])
    assert long.endswith("\n" + approvals.TEXT_CUT_MARKER)
    assert len(long) == approvals.APPROVAL_TEXT_MAX + 1 + len(approvals.TEXT_CUT_MARKER)


async def test_the_continuation_keeps_the_full_sources_when_the_text_is_cut():
    long = "z" * 70_000
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher", [long]), FakeAgent("first"))
    run_id = await run_workflow("long", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    assert only.text.endswith(approvals.TEXT_CUT_MARKER)
    await decide(only.id)
    assert long in fakes["first"].prompts[0]


async def test_set_item_run_open_and_interrupt_open_parts():
    install(FakeAgent("first"))
    run_id = await run_workflow("helpers", [step(1, agent="first")])
    async with SessionLocal() as s:
        a = await create_item_run(s, run_id=run_id, item_key="a", title="a", branches=[])
        b = await create_item_run(s, run_id=run_id, item_key="b", title="b", branches=[])
        sa = await create_step_run(s, run_id=run_id, item_run_id=a.id, branch_key=None,
                                   position=2, agent_name="first")
        sb = await create_step_run(s, run_id=run_id, item_run_id=b.id, branch_key=None,
                                   position=2, agent_name="first")
        with pytest.raises(ValueError):
            await set_item_run_open(s, a.id, status="success")
        await set_item_run_open(s, a.id, status="waiting")
        await set_step_run_waiting(s, sa.id)
    rows = await item_rows(run_id)
    assert rows["a"].status == "waiting" and rows["a"].finished_at is None
    async with SessionLocal() as s:
        await set_item_run_open(s, a.id, status="running")
        assert await interrupt_open_parts(s, run_id, error="x", item_run_id=a.id) == 1
        assert await interrupt_open_parts(s, run_id, error="x") == 2
        statuses = dict((await s.execute(
            select(WorkflowStepRun.id, WorkflowStepRun.status)
            .where(WorkflowStepRun.id.in_([sa.id, sb.id])))).all())
    rows = await item_rows(run_id)
    assert rows["a"].status == "interrupted" and rows["b"].status == "interrupted"
    assert statuses == {sa.id: "waiting", sb.id: "interrupted"}


@pytest.mark.parametrize("decision, summary", [
    ("approve", "2 item(s): 2 succeeded, 0 failed, 0 skipped."),
    ("reject", "2 item(s): 1 succeeded, 0 failed, 1 skipped, 1 rejected."),
])
async def test_a_decision_while_the_first_pass_still_runs(decision, summary):
    hold = asyncio.Event()
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", ["legal"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"),
                    FakeAgent("lawyer", hold=hold))
    async with SessionLocal() as s:
        await upsert_workflow(s, name="overlap", description="d", enabled=True,
                              branches=[BILLING, LEGAL], skip_seen_items=False,
                              max_parallel_items=2,
                              steps=branch_flow() + [step(1, agent="lawyer", branch="legal")])
        wf = await get_workflow_by_name(s, "overlap")
    run_id = await wr.start_workflow_run(wf, trigger="manual")
    await asyncio.wait_for(fakes["lawyer"].started.wait(), 5)
    for _ in range(100):
        if await approval_rows(run_id):
            break
        await asyncio.sleep(0.01)
    (only,) = await approval_rows(run_id)

    await approvals.decide(only.id, decision, "a@example.com")
    # The run task still runs m2: a settle from the decision leaves it alone.
    for _ in range(100):
        if not [t for t in approvals._tasks if not t.done()]:
            break
        await asyncio.sleep(0.01)
    assert (await run_row(run_id)).status == "running"

    hold.set()
    await drain()
    run = await run_row(run_id)
    assert run.status == "success" and run.summary == summary


# ---------------------------------------------------------------------------
# Fix round 1
# ---------------------------------------------------------------------------
async def _failed_run_without_open_approvals(name):
    """A run left `waiting` whose only approval was decided behind settle's
    back: its next settle writes an outcome."""
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow(name, branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    async with SessionLocal() as s:
        await decide_workflow_approval(s, only.id, decision="reject",
                                       decided_by=None, note=None)
    return run_id


async def test_the_settle_lock_is_kept_while_a_settle_waits_for_it(monkeypatch):
    run_id = await _failed_run_without_open_approvals("lock")
    gates = [asyncio.Event(), asyncio.Event()]
    entered: list[int] = []
    real = approvals.get_workflow_run

    async def gated(session, rid):
        index = len(entered)
        entered.append(index)
        if index < len(gates):
            await gates[index].wait()
        return await real(session, rid)

    monkeypatch.setattr(approvals, "get_workflow_run", gated)
    first = asyncio.create_task(approvals.settle_run(run_id))
    while not entered:
        await asyncio.sleep(0)
    lock_in_use = approvals._settle_locks[run_id]
    second = asyncio.create_task(approvals.settle_run(run_id))
    for _ in range(5):
        await asyncio.sleep(0)
    gates[0].set()
    assert await first == "failed"
    # The second settle holds or waits for this very lock: a third caller
    # must find it, not make a new one and run beside the second.
    assert approvals._settle_locks.get(run_id) is lock_in_use
    gates[1].set()
    assert await second is None
    # Nobody holds or waits for it any more, and the run is final.
    assert run_id not in approvals._settle_locks


async def test_a_main_line_continuation_in_flight_says_so_and_keeps_finished_at():
    hold = asyncio.Event()
    fakes = install(FakeAgent("first"), FakeAgent("brancher"),
                    FakeAgent("reader", items=items(("m1", ["billing"])), hold=hold))
    run_id = await run_workflow("continuing", main_flow(), branches=[BILLING])
    before = await run_row(run_id)
    assert before.status == "waiting" and before.finished_at is not None
    await approvals.decide((await approval_rows(run_id))[0].id, "approve", "a@example.com")
    await asyncio.wait_for(fakes["reader"].started.wait(), 5)

    assert await approvals.settle_run(run_id) == "waiting"
    during = await run_row(run_id)
    assert during.summary == "Continuing after approval at step 2."
    assert during.finished_at == before.finished_at

    hold.set()
    await drain()
    after = await run_row(run_id)
    assert after.status == "success"


async def test_a_settle_that_keeps_waiting_does_not_move_finished_at():
    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("still-waiting", branch_flow(), branches=[BILLING])
    before = await run_row(run_id)
    one, _two = await approval_rows(run_id)
    await decide(one.id, "reject")
    after = await run_row(run_id)
    assert after.status == "waiting"
    assert after.summary == ("2 item(s): 0 succeeded, 0 failed, 1 skipped, "
                             "1 rejected, 1 waiting for approval.")
    assert after.finished_at == before.finished_at


async def _interrupted_with_a_waiting_item(name, specs):
    install(FakeAgent("reader", items=items(*specs)),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow(name, branch_flow(), branches=[BILLING])
    # What a restart during the first pass leaves: the run and its running
    # items interrupted, the item at the approval still waiting.
    async with SessionLocal() as s:
        await s.execute(update(WorkflowRun).where(WorkflowRun.id == run_id)
                        .values(status="interrupted",
                                error="Run was still marked running at startup."))
        await s.execute(update(WorkflowItemRun)
                        .where(WorkflowItemRun.workflow_run_id == run_id,
                               WorkflowItemRun.status == "success")
                        .values(status="interrupted"))
        await s.commit()
    return run_id


async def test_an_interrupted_run_is_settled_when_its_last_approval_closes():
    run_id = await _interrupted_with_a_waiting_item(
        "interrupted", [("m1", ["billing"]), ("m2", [])])
    await decide((await approval_rows(run_id))[0].id)
    assert (await item_rows(run_id))["m1"].status == "success"
    run = await run_row(run_id)
    assert run.status == "partial"
    assert run.summary == "2 item(s): 1 succeeded, 1 failed, 0 skipped."


async def test_an_interrupted_run_whose_items_all_end_well_settles_partial_at_best():
    # The first pass was cut off: items it never reached have no rows, so a
    # recomputed interrupted run is never `success`, and keeps its reason.
    run_id = await _interrupted_with_a_waiting_item("interrupted-ok", [("m1", ["billing"])])
    await decide((await approval_rows(run_id))[0].id)
    run = await run_row(run_id)
    assert run.status == "partial" and run.summary == "1 item(s): 1 succeeded, 0 failed, 0 skipped."
    assert run.error == "Run was still marked running at startup."


async def test_an_interrupted_run_stays_interrupted_while_an_approval_is_open():
    run_id = await _interrupted_with_a_waiting_item(
        "interrupted-open", [("m1", ["billing"]), ("m2", ["billing"])])
    one, _two = await approval_rows(run_id)
    await decide(one.id)
    assert (await run_row(run_id)).status == "interrupted"


async def test_an_interrupted_run_without_approvals_is_never_touched():
    install(FakeAgent("first"))
    run_id = await run_workflow("no-approvals", [step(1, agent="first")])
    async with SessionLocal() as s:
        await s.execute(update(WorkflowRun).where(WorkflowRun.id == run_id)
                        .values(status="interrupted"))
        await s.commit()
    assert await approvals.settle_run(run_id) is None
    assert await approvals.settle_run(run_id, force=True) is None
    assert (await run_row(run_id)).status == "interrupted"


async def test_a_failed_approval_write_fails_the_step_and_the_item(monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("database gone https://user:pw@db.example.com/x")

    monkeypatch.setattr(approvals, "create_workflow_approval", broken)
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("broken", branch_flow(), branches=[BILLING])
    (approval_step,) = [s for s in await step_rows(run_id) if s.agent_name == "approval"]
    assert approval_step.status == "failed"
    assert approval_step.error == "Step 2 (approval) could not record its approval (RuntimeError)."
    assert approval_step.finished_at is not None
    m1 = (await item_rows(run_id))["m1"]
    assert m1.status == "failed" and m1.error == approval_step.error
    assert await approval_rows(run_id) == []
    assert (await run_row(run_id)).status == "failed"


async def test_an_expired_item_counts_as_seen():
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("expired-seen", branch_flow(), branches=[BILLING],
                                skip_seen=True)
    assert await approvals.expire_due(datetime.now(timezone.utc) + timedelta(days=8)) == 1
    await drain()
    assert (await approval_rows(run_id))[0].status == "expired"
    assert (await item_rows(run_id))["m1"].status == "rejected"
    run = await run_row(run_id)
    async with SessionLocal() as s:
        assert await item_succeeded_before(s, workflow_id=run.workflow_id, item_key="m1")
    later = await run_again("expired-seen")
    assert (await item_rows(later))["m1"].status == "skipped"


# ---------------------------------------------------------------------------
# Fix round 2
# ---------------------------------------------------------------------------
async def test_a_long_principal_is_stored_as_its_digest():
    import hashlib

    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("long-principal", branch_flow(), branches=[BILLING])
    one, two = await approval_rows(run_id)
    long_principal = "u" * 300 + "@example.com"
    answer = await decide(one.id, "reject", principal=long_principal)
    digest = "sha256:" + hashlib.sha256(long_principal.encode("utf-8")).hexdigest()
    assert answer["decided_by"] == digest
    exact = "e" * 255
    assert (await decide(two.id, "reject", principal=exact))["decided_by"] == exact


async def test_an_id_with_a_trailing_newline_is_refused_before_anything_is_read(monkeypatch):
    from fastapi import HTTPException

    from agents import workflow_approval_routes as routes

    async def must_not_read(*args, **kwargs):
        raise AssertionError("the approval was looked up")

    class NoBody:
        async def stream(self):
            raise AssertionError("the body was read")
            yield b""  # pragma: no cover

    monkeypatch.setattr(routes, "_one", must_not_read)
    bad = "0123abcd\n"
    with pytest.raises(HTTPException) as got:
        await routes.get_approval(bad)
    assert got.value.status_code == 404
    with pytest.raises(HTTPException) as got:
        await routes.decide_approval(bad, NoBody())
    assert got.value.status_code == 404


async def test_a_late_decision_whose_rejection_fails_still_answers_expired(monkeypatch):
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("late-broken", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    async with SessionLocal() as s:
        await s.execute(update(WorkflowApproval).where(WorkflowApproval.id == only.id)
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()
    real = approvals.finish_item_run

    async def broken(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(approvals, "finish_item_run", broken)
    with pytest.raises(approvals.ApprovalExpired):
        await approvals.decide(only.id, "approve", "a@example.com")
    await drain()
    (row,) = await approval_rows(run_id)
    assert row.status == "expired"
    assert (await item_rows(run_id))["m1"].status == "waiting"
    (approval_step,) = [s for s in await step_rows(run_id) if s.agent_name == "approval"]
    assert approval_step.status == "rejected"  # written before the item failed
    run = await run_row(run_id)
    assert run.status == "waiting"  # not settled with the ghost item

    # Within the grace the pass leaves it to the decision still acting on it.
    monkeypatch.setattr(approvals, "finish_item_run", real)
    assert await approvals.expire_due() == 0
    assert (await item_rows(run_id))["m1"].status == "waiting"
    # Nothing is open, but the rejection is unfinished: no settle with a ghost.
    assert (await run_row(run_id)).status == "waiting"

    # The retention pass (also run at startup) finishes what the decision
    # could not: the expired row's item is still waiting.
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert await approvals.expire_due(later) == 0
    assert (await item_rows(run_id))["m1"].status == "rejected"
    (approval_step,) = [s for s in await step_rows(run_id) if s.agent_name == "approval"]
    assert approval_step.status == "rejected"
    run = await run_row(run_id)
    assert run.status == "success" and "1 rejected" in run.summary
    skipped = len([s for s in await step_rows(run_id) if s.status == "skipped"])
    # Nothing is done twice on the next pass.
    assert await approvals.finish_rejections(later) == 0
    assert len([s for s in await step_rows(run_id) if s.status == "skipped"]) == skipped


async def test_a_rejection_that_fails_after_the_decision_is_finished_later(monkeypatch):
    install(FakeAgent("first"), FakeAgent("brancher"),
            FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("main-broken", main_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    real = approvals.finish_step_run

    async def broken(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(approvals, "finish_step_run", broken)
    answer = await approvals.decide(only.id, "reject", "a@example.com")
    assert answer["status"] == "rejected"
    assert (await run_row(run_id)).status == "waiting"
    monkeypatch.setattr(approvals, "finish_step_run", real)
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert await approvals.finish_rejections(later) == 1
    run = await run_row(run_id)
    assert run.status == "rejected" and run.summary == "Step 2 (approval) was rejected."
    (approval_step,) = [s for s in await step_rows(run_id) if s.agent_name == "approval"]
    assert approval_step.status == "rejected"
    assert await approvals.finish_rejections(later) == 0


# ---------------------------------------------------------------------------
# Fix round 3 (final review)
# ---------------------------------------------------------------------------
async def test_a_continuation_cancelled_during_its_preflight_interrupts_the_item(monkeypatch):
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("preflight-cancel", branch_flow(), branches=[BILLING],
                                skip_seen=True)
    (only,) = await approval_rows(run_id)
    in_preflight = asyncio.Event()

    async def slow_preflight(*args, **kwargs):
        in_preflight.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(wr, "_preflight", slow_preflight)
    await approvals.decide(only.id, "approve", "a@example.com")
    await asyncio.wait_for(in_preflight.wait(), 5)
    await approvals.cancel_all()
    rows = await item_rows(run_id)
    assert rows["m1"].status == "interrupted"
    assert rows["m1"].error == "Cancelled (app shutting down)."
    (closed,) = await approval_rows(run_id)
    assert closed.resume_status == "finished"
    assert (await run_row(run_id)).status == "failed"
    async with SessionLocal() as s:
        wf = await get_workflow_by_name(s, "preflight-cancel")
        assert not await item_succeeded_before(s, workflow_id=wf.id, item_key="m1")


async def test_the_startup_sweep_interrupts_an_item_the_continuation_never_reached():
    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", []))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("never-reached", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    # The decision was committed, then the process died: the item still waits.
    async with SessionLocal() as s:
        assert await decide_workflow_approval(s, only.id, decision="approve",
                                              decided_by="a@example.com", note=None)
    assert (await item_rows(run_id))["m1"].status == "waiting"
    assert await approvals.sweep_resuming_at_startup() == 1
    rows = await item_rows(run_id)
    assert rows["m1"].status == "interrupted" and rows["m1"].error == approvals.RESTART_TEXT
    run = await run_row(run_id)
    assert run.status == "partial"
    assert run.summary == "2 item(s): 1 succeeded, 1 failed, 0 skipped."


async def test_the_startup_sweep_leaves_an_item_that_waits_at_its_next_approval():
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("next-approval", [
        step(1, agent="reader", fan_out=True),
        step(1, agent="brancher", branch="billing"),
        approval(2, branch="billing", title="One"),
        step(3, agent="first", branch="billing"),
        approval(4, branch="billing", title="Two"),
        step(5, agent="second", branch="billing"),
    ], branches=[BILLING])
    (one,) = await approval_rows(run_id)
    await decide(one.id)
    # The continuation reached approval Two; the process died before it
    # marked itself finished.
    async with SessionLocal() as s:
        await s.execute(update(WorkflowApproval).where(WorkflowApproval.id == one.id)
                        .values(resume_status="running"))
        await s.commit()
    assert await approvals.sweep_resuming_at_startup() == 1
    assert (await item_rows(run_id))["m1"].status == "waiting"
    _one, two = await approval_rows(run_id)
    assert two.status == "waiting"
    assert (await run_row(run_id)).status == "waiting"


async def test_the_startup_pass_finishes_a_rejection_without_the_grace(monkeypatch):
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("startup-grace", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    real = approvals.finish_item_run

    async def broken(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(approvals, "finish_item_run", broken)
    await approvals.decide(only.id, "reject", "a@example.com")
    monkeypatch.setattr(approvals, "finish_item_run", real)
    # Decided seconds ago: the daily pass waits for the grace, startup does not.
    await approvals.expire_due()
    assert (await item_rows(run_id))["m1"].status == "waiting"
    await approvals.sweep_resuming_at_startup()
    assert (await item_rows(run_id))["m1"].status == "rejected"
    run = await run_row(run_id)
    assert run.status == "success" and "1 rejected" in run.summary


async def test_the_pass_settles_a_waiting_run_with_nothing_open(monkeypatch):
    install(FakeAgent("reader", items=items(("m1", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("orphan-waiting", branch_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    real = approvals.settle_run

    async def broken(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(approvals, "settle_run", broken)
    await approvals.decide(only.id, "reject", "a@example.com")
    monkeypatch.setattr(approvals, "settle_run", real)
    assert (await item_rows(run_id))["m1"].status == "rejected"
    assert (await run_row(run_id)).status == "waiting"
    await approvals.expire_due()
    run = await run_row(run_id)
    assert run.status == "success" and "1 rejected" in run.summary
    # The startup pass does the same.
    async with SessionLocal() as s:
        await s.execute(update(WorkflowRun).where(WorkflowRun.id == run_id)
                        .values(status="waiting"))
        await s.commit()
    await approvals.sweep_resuming_at_startup()
    assert (await run_row(run_id)).status == "success"


class CountingAgent(FakeAgent):
    """Records how many of its runs overlap."""

    def __init__(self, name):
        super().__init__(name)
        self.now = 0
        self.most = 0
        self.gate = asyncio.Event()

    async def run(self, prompt, **kwargs):
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            await self.gate.wait()
            return await super().run(prompt, **kwargs)
        finally:
            self.now -= 1


async def test_item_continuations_keep_to_max_parallel_items():
    counting = CountingAgent("first")
    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", ["billing"]),
                                            ("m3", ["billing"]))),
            FakeAgent("second"), FakeAgent("brancher"), counting)
    async with SessionLocal() as s:
        await upsert_workflow(s, name="parallel", description="d", enabled=True,
                              branches=[BILLING], max_parallel_items=1,
                              steps=branch_flow())
        wf = await get_workflow_by_name(s, "parallel")
    await wr.start_workflow_run(wf, trigger="manual")
    await drain()
    async with SessionLocal() as s:
        rows = await list_workflow_approvals(s, run_id=None)
    assert len(rows) == 3
    counting.gate.clear()
    for row in rows:
        await approvals.decide(row.id, "approve", "a@example.com")
    # Give every continuation the chance to reach the agent at once.
    for _ in range(50):
        await asyncio.sleep(0.02)
        if counting.now >= 3:
            break
    assert counting.most == 1
    counting.gate.set()
    await drain()
    assert len(counting.prompts) == 3
    assert counting.most == 1


def test_the_principal_key_is_public_in_notifications():
    from agents import notifications

    assert approvals.principal_key is notifications.principal_key


async def test_a_main_line_continuation_cancelled_in_its_preflight_ends_the_run(monkeypatch):
    install(FakeAgent("first"), FakeAgent("brancher"),
            FakeAgent("reader", items=items(("m1", ["billing"]))))
    run_id = await run_workflow("main-preflight-cancel", main_flow(), branches=[BILLING])
    (only,) = await approval_rows(run_id)
    in_preflight = asyncio.Event()

    async def slow_preflight(*args, **kwargs):
        in_preflight.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(wr, "_preflight", slow_preflight)
    await approvals.decide(only.id, "approve", "a@example.com")
    await asyncio.wait_for(in_preflight.wait(), 5)
    await approvals.cancel_all()
    (closed,) = await approval_rows(run_id)
    assert closed.resume_status == "finished"
    run = await run_row(run_id)
    assert run.status == "interrupted", run.error
    assert "shutting down" in run.error


async def test_a_second_continuation_is_not_interrupted_by_the_first_ones_cleanup():
    hold = asyncio.Event()
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second", hold=hold), FakeAgent("brancher"),
                    FakeAgent("first"))
    run_id = await run_workflow("two-continuations", [
        step(1, agent="reader", fan_out=True),
        step(1, agent="brancher", branch="billing"),
        approval(2, branch="billing", title="One"),
        step(3, agent="first", branch="billing"),
        approval(4, branch="billing", title="Two"),
        step(5, agent="second", branch="billing"),
    ], branches=[BILLING])
    (one,) = await approval_rows(run_id)
    await decide(one.id)
    _one, two = await approval_rows(run_id)
    # Approval Two is approved at once: its continuation sets the item
    # `running` and is still in its step...
    await approvals.decide(two.id, "approve", "a@example.com")
    await asyncio.wait_for(fakes["second"].started.wait(), 5)
    assert (await item_rows(run_id))["m1"].status == "running"
    # ...when continuation One's cleanup runs (its `finally`, late).
    async with SessionLocal() as s:
        first = approvals._snap(await s.get(WorkflowApproval, one.id))
    await approvals._close_stalled(first, cancelled=False)
    assert (await item_rows(run_id))["m1"].status == "running"
    hold.set()
    await drain()
    assert (await item_rows(run_id))["m1"].status == "success"
    assert (await run_row(run_id)).status == "success"
