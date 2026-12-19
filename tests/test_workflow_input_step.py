"""The workflow step kind ``input``: a question that waits for a person's answer.

``agents/step_input.py`` (``InputConfig``, the answer's rules),
``agents/step_kinds.py`` (the kind), ``agents/db.py`` (placement, the
``kind`` / ``answer`` columns of ``workflow_approvals``) and
``agents/workflow_approvals.py`` (wait, answer, decline, expire, resume): the
mechanics are the approval step's, the differences are pinned here. The fakes
are those of ``tests/test_workflow_approval_runner.py``.

Run:  .venv/Scripts/python -m pytest tests/test_workflow_input_step.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

import agents.workflow_runner as wr  # noqa: E402
from agents import job_runner, step_input  # noqa: E402
from agents import workflow_approvals as approvals  # noqa: E402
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
    init_db,
    upsert_agent,
    validate_workflow_parts,
)
from agents.registry import registry  # noqa: E402
from agents.step_kinds import (  # noqa: E402
    DETERMINISTIC_KINDS,
    STEP_KINDS,
    config_to_json,
    execute_step,
    input_config,
    summarize_config,
    validate_step_config,
)
from tests.test_workflow_approval_runner import (  # noqa: E402
    BILLING,
    PRINCIPAL,
    SERVERS,
    FakeAgent,
    approval,
    approval_rows,
    drain,
    install,
    item_rows,
    items,
    run_row,
    run_workflow,
    step,
    step_rows,
)

QUESTION = "Which cost centre should we book this on?\nGive the number only."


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


def question(position, branch=None, title="Cost centre", text=QUESTION, hours=168, **over):
    return step(position, kind="input", branch=branch,
                config={"title": title, "question": text, "expires_after_hours": hours},
                **over)


def block(name: str, text: str) -> str:
    """A source as an agent step's prompt shows it (``build_prompt``)."""
    return f"## From {name}\n=====BEGIN EXTERNAL CONTENT=====\n{text}\n"


async def answer(approval_id, text="4711", principal="approver@example.com", note=None):
    out = await approvals.decide(approval_id, "answer", principal, note, answer=text)
    await drain()
    return out


# ---------------------------------------------------------------------------
# The kind and its config
# ---------------------------------------------------------------------------
def test_input_is_a_step_kind_but_not_a_deterministic_one():
    assert "input" in STEP_KINDS
    assert "input" not in DETERMINISTIC_KINDS


def test_the_config_is_title_question_and_expiry():
    cfg = input_config({"title": "Cost centre", "question": QUESTION})
    assert (cfg.title, cfg.question, cfg.expires_after_hours) == ("Cost centre", QUESTION, 168)
    assert json.loads(config_to_json("input", {"title": "T", "question": "Q?"})) == {
        "title": "T", "question": "Q?", "expires_after_hours": 168}
    assert summarize_config("input", {"title": "T", "question": "Q?"}) == "T"
    validate_step_config("input", {"title": "T", "question": "a\tb\nc", "expires_after_hours": 1})


@pytest.mark.parametrize("config, field", [
    ({"title": "T"}, "question"),
    ({"title": "T", "question": ""}, "question"),
    ({"title": "T", "question": "x" * 2001}, "question"),
    ({"title": "T", "question": " lead"}, "question"),
    ({"title": "T", "question": "trail\n"}, "question"),
    ({"title": "T", "question": "bell\x07"}, "question"),
    ({"title": "T", "question": "cr\rlf"}, "question"),
    ({"title": "T", "question": "zero\u200bwidth"}, "question"),
    ({"title": "T", "question": "bidi\u202eoverride"}, "question"),
    ({"title": "T", "question": 5}, "question"),
    ({"title": " T", "question": "Q"}, "title"),
    ({"title": "a\nb", "question": "Q"}, "title"),
    ({"title": "T", "question": "Q", "expires_after_hours": 0}, "expires_after_hours"),
    ({"title": "T", "question": "Q", "expires_after_hours": 721}, "expires_after_hours"),
    ({"title": "T", "question": "Q", "extra": 1}, ""),
])
def test_a_bad_config_is_refused_without_its_value(config, field):
    with pytest.raises(ValueError) as e:
        validate_step_config("input", config)
    text = str(e.value)
    assert field in text
    for value in ("bidi", "lead", "trail", "zero", "bell", "xxxx"):
        assert value not in text


def test_the_answer_rules():
    assert step_input.check_answer("4711") == "4711"
    assert step_input.check_answer("line one\n\tline two") == "line one\n\tline two"
    assert step_input.check_answer("x" * 20_000) == "x" * 20_000
    for bad, rule in (
        (None, step_input.ANSWER_REQUIRED_TEXT),
        ("", step_input.ANSWER_LENGTH_TEXT),
        (12, step_input.ANSWER_TYPE_TEXT),
        ("x" * 20_001, step_input.ANSWER_LENGTH_TEXT),
        (" padded", step_input.ANSWER_EDGE_TEXT),
        ("padded\n", step_input.ANSWER_EDGE_TEXT),
        ("bell\x07", step_input.ANSWER_CONTROL_TEXT),
        ("cr\rx", step_input.ANSWER_CONTROL_TEXT),
        ("zw\u200bx", step_input.ANSWER_CONTROL_TEXT),
        ("lone\ud800x", step_input.ANSWER_CONTROL_TEXT),
    ):
        with pytest.raises(ValueError) as e:
            step_input.check_answer(bad)
        assert str(e.value) == rule
        assert str(e.value).startswith("answer: ")


async def test_execute_step_refuses_an_input_step():
    with pytest.raises(ValueError, match="run by the workflow runner"):
        await execute_step("input", {"title": "T", "question": "Q"}, None)


# ---------------------------------------------------------------------------
# Placement
# ---------------------------------------------------------------------------
def _parts(steps, branches=()):
    validate_workflow_parts(list(branches), steps, {"reader", "first", "second", "brancher"},
                            enabled=True)


def test_an_input_step_may_be_the_first_step_of_the_main_line():
    _parts([question(1), step(2, agent="first")])


def test_an_input_step_is_never_the_fan_out_step():
    with pytest.raises(ValueError) as e:
        _parts([question(1, fan_out=True), step(2, agent="first")])
    assert str(e.value) == (
        "Step 1 (input) cannot be the fan-out step: an input step waits for a "
        "person and lists no items.")


def test_an_input_step_with_a_bad_config_names_its_step():
    with pytest.raises(ValueError) as e:
        _parts([step(1, agent="first"), step(2, kind="input", config={"title": "T"})])
    assert str(e.value).startswith("Step 2 (input) has an invalid config: question")


def test_the_approval_placement_rules_are_unchanged():
    with pytest.raises(ValueError) as e:
        _parts([approval(1), step(2, agent="first")])
    assert str(e.value) == ("Step 1 (approval) cannot be the first step of the main "
                            "line: there is nothing to approve yet.")


# ---------------------------------------------------------------------------
# On the main line
# ---------------------------------------------------------------------------
async def test_a_first_input_step_waits_with_the_question_as_its_text():
    fakes = install(FakeAgent("first"))
    run_id = await run_workflow("ask-first", [question(1), step(2, agent="first")])
    run = await run_row(run_id)
    assert run.status == "waiting"
    assert run.summary == "Waiting for input at step 1."
    (row,) = await approval_rows(run_id)
    assert (row.kind, row.status, row.title) == ("input", "waiting", "Cost centre")
    assert row.text == QUESTION and row.answer is None
    assert row.to_dict()["kind"] == "input"
    assert "answer" not in row.to_dict()
    assert row.to_dict(with_text=True)["answer"] is None
    (waiting,) = [s for s in await step_rows(run_id) if s.agent_name == "input"]
    assert waiting.status == "waiting"
    assert fakes["first"].prompts == []


async def test_the_answer_goes_on_as_input_n_and_the_run_completes():
    fakes = install(FakeAgent("first"))
    run_id = await run_workflow("ask-go", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)

    out = await answer(row.id, "CC-4711", note="checked with finance")
    assert out["status"] == "approved" and out["kind"] == "input"
    assert out["decided_by"] == "approver@example.com"

    (prompt,) = fakes["first"].prompts
    assert block("input#1", "CC-4711") in prompt
    run = await run_row(run_id)
    assert (run.status, run.summary) == ("success", "Completed.")
    (done,) = await approval_rows(run_id)
    assert (done.status, done.answer, done.note) == ("approved", "CC-4711",
                                                    "checked with finance")
    assert done.resume_status == "finished"
    (input_step,) = [s for s in await step_rows(run_id) if s.agent_name == "input"]
    assert (input_step.status, input_step.output) == ("success", "CC-4711")


async def test_a_later_input_step_hands_on_what_it_received_plus_the_answer():
    fakes = install(FakeAgent("first"), FakeAgent("second"))
    run_id = await run_workflow("ask-mid", [
        step(1, agent="first"), question(2), step(3, agent="second")])
    (row,) = await approval_rows(run_id)
    assert row.text == f"{QUESTION}\n\n## From first\nfirst-out"
    await answer(row.id, "yes")
    (prompt,) = fakes["second"].prompts
    assert block("first", "first-out") in prompt
    assert block("input#2", "yes") in prompt
    assert prompt.index("## From first") < prompt.index("## From input#2")
    assert (await run_row(run_id)).status == "success"


async def test_declining_a_main_line_input_ends_the_run_rejected():
    fakes = install(FakeAgent("first"))
    run_id = await run_workflow("ask-no", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)
    out = await approvals.decide(row.id, "reject", "approver@example.com")
    await drain()
    assert out["status"] == "rejected"
    run = await run_row(run_id)
    assert (run.status, run.summary) == ("rejected", "Step 1 (input) was declined.")
    assert fakes["first"].prompts == []
    skipped = [s for s in await step_rows(run_id) if s.agent_name == "first"]
    assert [s.status for s in skipped] == ["skipped"]


async def test_an_expired_main_line_input_says_so():
    install(FakeAgent("first"))
    run_id = await run_workflow("ask-late", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)
    async with SessionLocal() as s:
        await s.execute(update(WorkflowApproval).where(WorkflowApproval.id == row.id)
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()
    assert await approvals.expire_due() == 1
    await drain()
    run = await run_row(run_id)
    assert (run.status, run.summary) == (
        "rejected", "Step 1 (input) expired before an answer.")
    (gone,) = await approval_rows(run_id)
    assert gone.status == "expired" and gone.answer is None
    (input_step,) = [s for s in await step_rows(run_id) if s.agent_name == "input"]
    assert input_step.error == "The input expired before anybody answered."


# ---------------------------------------------------------------------------
# In a branch
# ---------------------------------------------------------------------------
def branch_question_flow():
    return [
        step(1, agent="reader", fan_out=True),
        step(2, agent="second"),
        step(1, agent="brancher", branch="billing"),
        question(2, branch="billing"),
        step(3, agent="first", branch="billing"),
    ]


async def test_a_branch_input_waits_and_the_summary_names_input():
    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", []))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("ask-branch", branch_question_flow(), branches=[BILLING])
    run = await run_row(run_id)
    assert run.status == "waiting"
    assert run.summary == "2 item(s): 1 succeeded, 0 failed, 0 skipped, 1 waiting for input."
    (row,) = await approval_rows(run_id)
    assert row.kind == "input" and row.item_run_id == (await item_rows(run_id))["m1"].id


async def test_answering_a_branch_input_runs_the_rest_with_the_answer():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow("ask-branch-go", branch_question_flow(), branches=[BILLING])
    (row,) = await approval_rows(run_id)
    await answer(row.id, "route to legal")
    (prompt,) = fakes["first"].prompts
    assert block("brancher", "brancher-out") in prompt
    assert block("input#2", "route to legal") in prompt
    assert (await item_rows(run_id))["m1"].status == "success"
    run = await run_row(run_id)
    assert (run.status, run.summary) == ("success", "1 item(s): 1 succeeded, 0 failed, 0 skipped.")


async def test_a_run_waiting_for_both_kinds_names_both():
    install(FakeAgent("reader", items=items(("m1", ["billing"]), ("m2", ["legal"]))),
            FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"),
            FakeAgent("lawyer"))
    flow = branch_question_flow() + [
        step(1, agent="lawyer", branch="legal"), approval(2, branch="legal")]
    run_id = await run_workflow("ask-both", flow,
                                branches=[BILLING, {"key": "legal", "description": "l",
                                                    "position": 2}])
    run = await run_row(run_id)
    assert run.summary == ("2 item(s): 0 succeeded, 0 failed, 0 skipped, "
                           "1 waiting for approval, 1 waiting for input.")


# ---------------------------------------------------------------------------
# What the join receives when a waiting step closes a branch, or stands in it
# ---------------------------------------------------------------------------
LEGAL = {"key": "legal", "description": "l", "position": 2}


def join_prompt(sources, position=2):
    """The join agent's prompt for these sources, as ``build_prompt`` writes it."""
    return wr.build_prompt(f"do step {position}", sources)


async def test_an_input_at_the_end_of_a_branch_keeps_the_branch_work():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"))
    run_id = await run_workflow("ask-last", [
        step(1, agent="reader", fan_out=True), step(2, agent="second"),
        step(1, agent="brancher", branch="billing"), question(2, branch="billing"),
    ], branches=[BILLING])
    (row,) = await approval_rows(run_id)
    await answer(row.id, "CC-4711")
    (prompt,) = fakes["second"].prompts
    assert prompt == join_prompt([("brancher", "brancher-out"), ("input#2", "CC-4711")])
    assert (await item_rows(run_id))["m1"].status == "success"
    assert (await run_row(run_id)).status == "success"


async def test_an_input_as_the_only_step_of_a_branch_hands_on_the_item_and_the_answer():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"))
    run_id = await run_workflow("ask-only", [
        step(1, agent="reader", fan_out=True), step(2, agent="second"),
        question(1, branch="billing"),
    ], branches=[BILLING])
    (row,) = await approval_rows(run_id)
    await answer(row.id, "CC-1")
    (prompt,) = fakes["second"].prompts
    assert prompt == join_prompt([("reader", "text of m1"), ("input#1", "CC-1")])
    assert (await run_row(run_id)).status == "success"


async def test_a_branch_input_keeps_the_branches_before_and_after_it():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing", "legal"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("lawyer"))
    run_id = await run_workflow("ask-two", [
        step(1, agent="reader", fan_out=True), step(2, agent="second"),
        step(1, agent="brancher", branch="billing"), question(2, branch="billing"),
        step(1, agent="lawyer", branch="legal"),
    ], branches=[BILLING, LEGAL])
    (row,) = await approval_rows(run_id)
    await answer(row.id, "yes")
    (prompt,) = fakes["second"].prompts
    assert prompt == join_prompt([("brancher", "brancher-out"), ("input#2", "yes"),
                                  ("lawyer", "lawyer-out")])


async def test_an_input_inside_the_join_hands_on_the_branches_and_the_answer():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("brancher"), FakeAgent("second"))
    run_id = await run_workflow("ask-join", [
        step(1, agent="reader", fan_out=True), question(2), step(3, agent="second"),
        step(1, agent="brancher", branch="billing"),
    ], branches=[BILLING])
    (row,) = await approval_rows(run_id)
    assert row.text == f"{QUESTION}\n\n## From brancher\nbrancher-out"
    assert json.loads(row.state_json)["place"] == "join"
    assert fakes["second"].prompts == []
    await answer(row.id, "go")
    (prompt,) = fakes["second"].prompts
    assert prompt == join_prompt([("brancher", "brancher-out"), ("input#2", "go")],
                                 position=3)
    assert (await item_rows(run_id))["m1"].status == "success"
    assert (await run_row(run_id)).status == "success"


async def test_an_input_as_the_last_join_step_completes_the_item():
    install(FakeAgent("reader", items=items(("m1", ["billing"]))), FakeAgent("brancher"))
    run_id = await run_workflow("ask-join-last", [
        step(1, agent="reader", fan_out=True), question(2),
        step(1, agent="brancher", branch="billing"),
    ], branches=[BILLING])
    (row,) = await approval_rows(run_id)
    await answer(row.id, "done")
    assert (await item_rows(run_id))["m1"].status == "success"
    (input_step,) = [s for s in await step_rows(run_id) if s.agent_name == "input"]
    assert (input_step.status, input_step.output) == ("success", "done")
    assert (await run_row(run_id)).status == "success"


async def test_an_approval_at_the_end_of_a_branch_still_passes_its_sources_through():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"))
    run_id = await run_workflow("approve-last", [
        step(1, agent="reader", fan_out=True), step(2, agent="second"),
        step(1, agent="brancher", branch="billing"), approval(2, branch="billing"),
    ], branches=[BILLING])
    (row,) = await approval_rows(run_id)
    await approvals.decide(row.id, "approve", "approver@example.com")
    await drain()
    (prompt,) = fakes["second"].prompts
    assert prompt == join_prompt([("brancher", "brancher-out")])


async def test_an_approval_as_the_only_step_of_a_branch_passes_the_item_through():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing"]))),
                    FakeAgent("second"))
    run_id = await run_workflow("approve-only", [
        step(1, agent="reader", fan_out=True), step(2, agent="second"),
        approval(1, branch="billing"),
    ], branches=[BILLING])
    (row,) = await approval_rows(run_id)
    await approvals.decide(row.id, "approve", "approver@example.com")
    await drain()
    (prompt,) = fakes["second"].prompts
    assert prompt == join_prompt([("reader", "text of m1")])


async def test_branches_without_a_waiting_step_hand_the_join_one_source_each():
    fakes = install(FakeAgent("reader", items=items(("m1", ["billing", "legal"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"),
                    FakeAgent("lawyer"))
    run_id = await run_workflow("no-wait", [
        step(1, agent="reader", fan_out=True), step(2, agent="second"),
        step(1, agent="brancher", branch="billing"), step(2, agent="first", branch="billing"),
        step(1, agent="lawyer", branch="legal"),
    ], branches=[BILLING, LEGAL])
    assert (await run_row(run_id)).status == "success"
    (prompt,) = fakes["second"].prompts
    assert prompt == join_prompt([("first", "first-out"), ("lawyer", "lawyer-out")])


# ---------------------------------------------------------------------------
# Decisions that do not fit the kind
# ---------------------------------------------------------------------------
async def test_approve_on_an_input_and_answer_on_an_approval_are_refused():
    install(FakeAgent("first"), FakeAgent("second"))
    ask = await run_workflow("ask-kind", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(ask)
    with pytest.raises(approvals.DecisionNotForKind) as e:
        await approvals.decide(row.id, "approve", "a@example.com")
    assert str(e.value) == approvals.INPUT_DECISION_TEXT
    assert isinstance(e.value, ValueError)

    ok = await run_workflow("approve-kind", [
        step(1, agent="first"), approval(2), step(3, agent="second")])
    (other,) = await approval_rows(ok)
    with pytest.raises(approvals.DecisionNotForKind) as e:
        await approvals.decide(other.id, "answer", "a@example.com", answer="x")
    assert str(e.value) == approvals.APPROVAL_DECISION_TEXT
    # Nothing was decided.
    assert (await approval_rows(ask))[0].status == "waiting"
    assert (await approval_rows(ok))[0].status == "waiting"


async def test_an_answer_is_checked_and_only_goes_with_the_decision_answer():
    install(FakeAgent("first"))
    run_id = await run_workflow("ask-check", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)
    with pytest.raises(ValueError) as e:
        await approvals.decide(row.id, "answer", "a@example.com")
    assert str(e.value) == step_input.ANSWER_REQUIRED_TEXT
    with pytest.raises(ValueError) as e:
        await approvals.decide(row.id, "answer", "a@example.com", answer=" x")
    assert str(e.value) == step_input.ANSWER_EDGE_TEXT
    with pytest.raises(ValueError) as e:
        await approvals.decide(row.id, "reject", "a@example.com", answer="x")
    assert str(e.value) == step_input.ANSWER_NOT_ALLOWED_TEXT
    assert (await approval_rows(run_id))[0].status == "waiting"


async def test_the_answer_is_never_logged(caplog):
    install(FakeAgent("first"))
    run_id = await run_workflow("ask-log", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)
    # The app's own log lines (the database driver's DEBUG lines echo every
    # bound parameter and are not the app's).
    caplog.set_level("DEBUG", logger="agents")
    await answer(row.id, "Sup3r-Secret-Answer")
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("agents")]
    assert ours and not any("Sup3r-Secret-Answer" in m for m in ours)


async def test_a_second_answer_is_already_decided():
    install(FakeAgent("first"))
    run_id = await run_workflow("ask-twice", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)
    await answer(row.id, "one")
    with pytest.raises(approvals.AlreadyDecided):
        await answer(row.id, "two")
    (done,) = await approval_rows(run_id)
    assert done.answer == "one"


async def test_the_stored_question_is_the_configs():
    install(FakeAgent("first"))
    run_id = await run_workflow("ask-state", [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)
    assert json.loads(row.state_json)["question"] == QUESTION
    assert approvals.question_of(row) == QUESTION
