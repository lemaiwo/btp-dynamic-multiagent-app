"""The admin routes of workflow approvals: list, read, decide.

``agents/workflow_approval_routes.py`` (included by ``agents/admin.py``):
``GET /admin/api/workflow-approvals``, ``GET .../{id}`` and ``POST
.../{id}/decision``, plus the ``approvals`` of the workflow run detail. Runs
are driven with the fakes of ``tests/test_workflow_approval_runner.py``; the
routes are called through the real app (its middleware binds the local
principal ``local-dev``) except for the scope test, which mounts the router
on a bare app with a stub validator as ``tests/test_notifications.py`` does.

Run:  .venv/Scripts/python -m pytest tests/test_workflow_approval_routes.py -q
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

import agents.workflow_runner as wr  # noqa: E402
import app as app_module  # noqa: E402
from agents import auth, job_runner  # noqa: E402
from agents import workflow_approval_routes as routes  # noqa: E402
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
    create_workflow_approval,
    get_workflow_approval,
    init_db,
    upsert_agent,
)
from agents.registry import registry  # noqa: E402
from tests.test_workflow_approval_runner import (  # noqa: E402
    BILLING,
    PRINCIPAL,
    SERVERS,
    FakeAgent,
    approval,
    approval_rows,
    branch_flow,
    drain,
    install,
    item_rows,
    items,
    run_row,
    run_workflow,
    step,
    step_rows,
)

BASE = "/admin/api/workflow-approvals"
SECRET = "S3cr3t_Zx9!tok"
LIST_KEYS = {
    "id", "workflow_run_id", "workflow_id", "item_run_id", "step_run_id",
    "branch_key", "position", "title", "status", "resume_status", "decided_by",
    "decided_at", "created_at", "expires_at", "workflow_name", "item_title",
    # 2.61.0: the waiting step's kind (approval | input); an input's answer.
    "kind",
    # 2.63.0: the decider's name from their token, or null.
    "decided_by_name",
}
ONE_KEYS = LIST_KEYS | {"text", "note", "answer"}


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


@pytest.fixture
async def client():
    transport = ASGITransport(app=app_module.app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def waiting_branch(name="branchwait", item_title="m1") -> tuple[str, dict]:
    """A run whose item m1 waits at the billing branch's approval step."""
    fakes = install(FakeAgent("reader", items=items((item_title, ["billing"]))),
                    FakeAgent("second"), FakeAgent("brancher"), FakeAgent("first"))
    run_id = await run_workflow(name, branch_flow(), branches=[BILLING])
    return run_id, fakes


async def decide_route(client, approval_id: str, body: Any, **kwargs) -> Any:
    if isinstance(body, (bytes, str)):
        r = await client.post(f"{BASE}/{approval_id}/decision", content=body,
                              headers={"content-type": "application/json"}, **kwargs)
    else:
        r = await client.post(f"{BASE}/{approval_id}/decision", json=body, **kwargs)
    await drain()
    return r


def parsed(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    assert stamp.tzinfo is not None and stamp.utcoffset() == timedelta(0), value
    return stamp


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------
async def test_the_list_answers_waiting_approvals_without_text(client):
    run_id, _ = await waiting_branch()
    r = await client.get(BASE)
    assert r.status_code == 200, r.text
    (item,) = r.json()
    assert set(item) == LIST_KEYS
    assert item["status"] == "waiting" and item["workflow_run_id"] == run_id
    assert item["workflow_name"] == "branchwait" and item["item_title"] == "m1"
    assert item["title"] == "Check it" and item["branch_key"] == "billing"
    assert item["position"] == 2 and item["decided_by"] is None
    parsed(item["created_at"]), parsed(item["expires_at"])
    assert "brancher-out" not in r.text  # the text stays behind the one-approval route


async def test_the_list_filters_by_status_newest_first(client):
    first_run, _ = await waiting_branch("wf-a")
    second_run, _ = await waiting_branch("wf-b")
    (older,) = await approval_rows(first_run)
    await approvals.decide(older.id, "reject", "x")
    await drain()

    waiting = (await client.get(BASE)).json()
    assert [a["workflow_run_id"] for a in waiting] == [second_run]
    assert [a["workflow_run_id"] for a in (await client.get(f"{BASE}?status=rejected")).json()] \
        == [first_run]
    assert (await client.get(f"{BASE}?status=approved")).json() == []
    assert (await client.get(f"{BASE}?status=expired")).json() == []
    every = (await client.get(f"{BASE}?status=all")).json()
    assert [a["workflow_run_id"] for a in every] == [second_run, first_run]


async def test_a_main_line_approval_has_no_item_title(client):
    install(FakeAgent("first"), FakeAgent("reader", items=[]))
    await run_workflow("mainwait", [
        step(1, agent="first"), approval(2), step(3, agent="reader", fan_out=True),
    ])
    (item,) = (await client.get(BASE)).json()
    assert item["item_run_id"] is None and item["item_title"] is None
    assert item["workflow_name"] == "mainwait"


async def test_the_list_caps_at_200(client):
    async with SessionLocal() as s:
        for n in range(203):
            await create_workflow_approval(
                s, workflow_run_id=str(uuid.uuid4()), workflow_id=1,
                step_run_id=str(uuid.uuid4()), position=2, title=f"t{n}",
                text=None, state_json=None, commit=False,
            )
        await s.commit()
    body = (await client.get(BASE)).json()
    assert len(body) == 200
    # Rows of a run that no longer exists answer null names.
    assert body[0]["workflow_name"] is None and body[0]["item_title"] is None


@pytest.mark.parametrize("bad", ["Waiting", "open", SECRET, "", "waiting,all"])
async def test_an_unknown_status_filter_is_one_fixed_refusal(client, bad):
    r = await client.get(BASE, params={"status": bad})
    assert r.status_code == 422
    assert r.json() == {"detail": routes.STATUS_REFUSED}
    assert SECRET not in r.text


# ---------------------------------------------------------------------------
# One approval
# ---------------------------------------------------------------------------
async def test_one_approval_carries_its_text_and_note(client):
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    r = await client.get(f"{BASE}/{only.id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == ONE_KEYS
    assert body["text"] == "## From brancher\nbrancher-out" and body["note"] is None
    assert body["workflow_name"] == "branchwait" and body["item_title"] == "m1"
    assert "state_json" not in body and "sources" not in r.text


@pytest.mark.parametrize("bad", [
    str(uuid.uuid4()),                 # well formed, unknown
    "A" * 8, "x" * 37, "abc_def", SECRET, "0" * 37, "0123456789abcdef!",
])
async def test_an_unknown_or_malformed_id_is_404(client, bad):
    for r in (await client.get(f"{BASE}/{bad}"),
              await decide_route(client, bad, {"decision": "approve"})):
        assert r.status_code == 404, (bad, r.status_code)
        assert r.json() == {"detail": routes.NOT_FOUND}
        assert SECRET not in r.text


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------
async def test_approve_through_the_route_resumes_the_run(client):
    run_id, fakes = await waiting_branch()
    (only,) = await approval_rows(run_id)
    r = await decide_route(client, only.id, {"decision": "approve", "note": "ok\n\tgo"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == ONE_KEYS
    assert body["status"] == "approved" and body["decided_by"] == "local-dev"
    assert body["note"] == "ok\n\tgo" and body["text"] == "## From brancher\nbrancher-out"
    assert body["resume_status"] in ("running", "finished")
    parsed(body["decided_at"])

    assert len(fakes["first"].prompts) == 1
    assert (await run_row(run_id)).status == "success"
    assert (await item_rows(run_id))["m1"].status == "success"


async def test_reject_through_the_route_skips_the_rest(client):
    run_id, fakes = await waiting_branch()
    (only,) = await approval_rows(run_id)
    r = await decide_route(client, only.id, {"decision": "reject"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "rejected" and r.json()["note"] is None
    assert fakes["first"].prompts == []
    assert (await item_rows(run_id))["m1"].status == "rejected"
    run = await run_row(run_id)
    assert run.status == "success" and run.summary.endswith(", 1 rejected.")


async def test_a_second_decision_is_409_and_nothing_runs_twice(client):
    run_id, fakes = await waiting_branch()
    (only,) = await approval_rows(run_id)
    assert (await decide_route(client, only.id, {"decision": "approve"})).status_code == 200
    for decision in ("approve", "reject"):
        r = await decide_route(client, only.id, {"decision": decision})
        assert r.status_code == 409
        assert r.json() == {"detail": "This approval was already decided."}
    assert len(fakes["first"].prompts) == 1
    assert (await get_one(only.id)).status == "approved"


async def get_one(approval_id):
    async with SessionLocal() as s:
        return await get_workflow_approval(s, approval_id)


async def make_overdue(approval_id):
    async with SessionLocal() as s:
        await s.execute(update(WorkflowApproval).where(WorkflowApproval.id == approval_id)
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        await s.commit()


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_a_late_decision_expires_the_approval_and_is_409(client, decision):
    run_id, fakes = await waiting_branch()
    (only,) = await approval_rows(run_id)
    await make_overdue(only.id)

    r = await decide_route(client, only.id, {"decision": decision, "note": "late"})
    assert r.status_code == 409
    assert r.json() == {"detail": "This approval has expired."}

    row = await get_one(only.id)
    assert row.status == "expired" and row.decided_by is None and row.note is None
    assert row.resume_status is None
    assert fakes["first"].prompts == []
    assert (await item_rows(run_id))["m1"].status == "rejected"
    by_place = {(s.branch_key, s.position): s for s in await step_rows(run_id)}
    assert by_place[("billing", 2)].status == "rejected"
    assert by_place[("billing", 3)].status == "skipped"
    assert (await run_row(run_id)).status == "success"

    # Expired stays expired: a further decision gets the same answer.
    r = await decide_route(client, only.id, {"decision": "approve"})
    assert r.status_code == 409 and r.json() == {"detail": "This approval has expired."}


async def test_an_approval_the_retention_pass_expired_answers_expired(client):
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    assert await approvals.expire_due(datetime.now(timezone.utc) + timedelta(days=8)) == 1
    await drain()
    r = await decide_route(client, only.id, {"decision": "reject"})
    assert r.status_code == 409 and r.json() == {"detail": "This approval has expired."}


async def test_decide_itself_expires_a_late_decision():
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    await make_overdue(only.id)
    with pytest.raises(approvals.ApprovalExpired):
        await approvals.decide(only.id, "approve", "someone")
    await drain()
    assert (await get_one(only.id)).status == "expired"
    # It is an AlreadyDecided too, so a caller that knows only that still refuses.
    assert issubclass(approvals.ApprovalExpired, approvals.AlreadyDecided)


@pytest.mark.parametrize("decision", ["approved", "expired", "APPROVE", "", None, 1, ["approve"]])
async def test_decide_refuses_another_decision_without_its_value(decision):
    with pytest.raises(ValueError) as e:
        await approvals.decide(str(uuid.uuid4()), decision, "x")
    assert str(e.value) == "decision: must be approve, reject or expire"


async def test_decide_still_lets_the_expiry_pass_expire():
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    await make_overdue(only.id)
    assert await approvals.expire_due() == 1
    await drain()
    assert (await get_one(only.id)).status == "expired"


@pytest.mark.parametrize("note", ["x" * 2001, f"{SECRET}\x00", f"{SECRET}\r", 5, ["n"]])
async def test_decide_refuses_a_bad_note_naming_the_field_only(note):
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    with pytest.raises(ValueError) as e:
        await approvals.decide(only.id, "approve", "x", note)
    assert str(e.value).startswith("note: ") and SECRET not in str(e.value)
    assert (await get_one(only.id)).status == "waiting"


async def test_decide_accepts_a_note_of_2000_characters():
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    await approvals.decide(only.id, "reject", "x", "n" * 2000)
    await drain()
    assert (await get_one(only.id)).note == "n" * 2000


@pytest.mark.parametrize("body, detail", [
    (b"not json " + SECRET.encode(), "BODY"),
    (json.dumps([SECRET]), "BODY"),
    (json.dumps(SECRET), "BODY"),
    (b"\xff\xfe" + SECRET.encode(), "BODY"),
    ({}, "KEYS"),
    ({"note": SECRET}, "KEYS"),
    ({"decision": "approve", "colour": SECRET}, "KEYS"),
    ({"decision": "approve", SECRET: 1}, "KEYS"),
    ({"decision": SECRET}, "DECISION"),
    ({"decision": "expire"}, "DECISION"),
    ({"decision": "approved"}, "DECISION"),
    ({"decision": None}, "DECISION"),
    ({"decision": ["approve"]}, "DECISION"),
    ({"decision": "approve", "note": 5}, "NOTE_TYPE"),
    ({"decision": "approve", "note": [SECRET]}, "NOTE_TYPE"),
    ({"decision": "approve", "note": SECRET + "x" * 2000}, "NOTE_LONG"),
    ({"decision": "approve", "note": SECRET + "\x00"}, "NOTE_CONTROL"),
    ({"decision": "approve", "note": SECRET + "\x1b[31m"}, "NOTE_CONTROL"),
    ({"decision": "approve", "note": SECRET + "\r"}, "NOTE_CONTROL"),
    (json.dumps({"decision": "approve", "note": SECRET + "\ud800"}), "NOTE_CONTROL"),
])
async def test_a_refused_body_is_one_fixed_text_and_decides_nothing(client, body, detail, caplog):
    run_id, fakes = await waiting_branch()
    (only,) = await approval_rows(run_id)
    caplog.set_level(logging.INFO)
    r = await decide_route(client, only.id, body)
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": getattr(routes, f"{detail}_REFUSED")}
    assert SECRET not in r.text and SECRET not in caplog.text
    row = await get_one(only.id)
    assert row.status == "waiting" and row.note is None
    assert fakes["first"].prompts == []


async def test_a_body_over_96_kb_is_refused_unread(client):
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    body = json.dumps({"decision": "approve", "note": SECRET * 8000})
    assert len(body.encode()) > routes.BODY_MAX
    r = await decide_route(client, only.id, body)
    assert r.status_code == 413
    assert r.json() == {"detail": "The request body is larger than 96 KB"}
    assert SECRET not in r.text
    assert (await get_one(only.id)).status == "waiting"


async def test_a_long_note_in_four_byte_characters_is_not_refused_for_its_size(client):
    """2,000 code points of four bytes each (8 KB) and more over 16 KB in
    whitespace: the size is no reason to refuse it (the old limit was 16 KB)."""
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    body = json.dumps({"decision": "reject", "note": "\U0001F600" * 2000},
                      ensure_ascii=False) + " " * 20_000
    r = await decide_route(client, only.id, body.encode("utf-8"))
    assert r.status_code == 200, r.text
    assert (await get_one(only.id)).status == "rejected"


async def test_a_null_note_is_no_note(client):
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    r = await decide_route(client, only.id, {"decision": "reject", "note": None})
    assert r.status_code == 200 and r.json()["note"] is None


async def test_the_decision_is_logged_without_the_note(client, caplog):
    run_id, _ = await waiting_branch()
    (only,) = await approval_rows(run_id)
    caplog.set_level(logging.INFO)
    r = await decide_route(client, only.id, {"decision": "reject", "note": SECRET})
    assert r.status_code == 200
    assert SECRET not in caplog.text
    assert f"Workflow approval {only.id} decided: reject by local-dev" in caplog.text


# ---------------------------------------------------------------------------
# The run detail, the run list and the bell
# ---------------------------------------------------------------------------
async def test_the_run_detail_lists_the_approvals_without_text(client):
    run_id, _ = await waiting_branch()
    r = await client.get(f"/admin/api/workflow-runs/{run_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    (one,) = body["approvals"]
    assert set(one) == LIST_KEYS - {"workflow_name", "item_title"}
    assert one["status"] == "waiting"
    assert "brancher-out" not in json.dumps(body["approvals"])
    assert body["run"]["status"] == "waiting"


async def test_a_run_without_approvals_has_an_empty_list(client):
    install(FakeAgent("reader", items=items(("m1", [])),), FakeAgent("second"))
    run_id = await run_workflow("plain", [step(1, agent="reader", fan_out=True),
                                          step(2, agent="second")])
    body = (await client.get(f"/admin/api/workflow-runs/{run_id}")).json()
    assert body["approvals"] == []


async def test_the_run_list_shows_a_waiting_run(client):
    run_id, _ = await waiting_branch()
    r = await client.get("/admin/api/workflow-runs")
    assert r.status_code == 200
    (run,) = [x for x in r.json() if x["id"] == run_id]
    assert run["status"] == "waiting"


async def test_a_waiting_run_rings_the_bell(client):
    run_id, _ = await waiting_branch()
    r = await client.get("/admin/api/notifications")
    assert r.status_code == 200
    (item,) = [i for i in r.json()["items"] if i["run_id"] == run_id]
    assert item["status"] == "waiting" and item["kind"] == "workflow"


# ---------------------------------------------------------------------------
# Who may call
# ---------------------------------------------------------------------------
def test_every_route_requires_the_admin_scope():
    assert {(r.path, m) for r in routes.router.routes for m in r.methods} == {
        ("/api/workflow-approvals", "GET"),
        ("/api/workflow-approvals/{approval_id}", "GET"),
        ("/api/workflow-approvals/{approval_id}/decision", "POST"),
    }
    for route in routes.router.routes:
        deps = [d.call for d in route.dependant.dependencies]
        assert auth.require_admin in deps, route.path


def test_the_app_serves_the_routes_under_admin_api():
    paths = app_module.app.openapi()["paths"]
    assert "get" in paths[BASE]
    assert "get" in paths[BASE + "/{approval_id}"]
    assert "post" in paths[BASE + "/{approval_id}/decision"]


class _StubValidator:
    xsappname = "app"

    def __init__(self, claims: dict[str, dict[str, Any]]) -> None:
        self._claims = claims

    def validate(self, token: str) -> dict[str, Any]:
        if token not in self._claims:
            raise HTTPException(status_code=401, detail="Invalid token")
        return self._claims[token]

    def has_scope(self, payload: dict[str, Any], scope: str) -> bool:
        return scope in (payload.get("scope") or [])


async def test_without_the_admin_scope_every_route_is_refused(monkeypatch):
    run_id, fakes = await waiting_branch()
    (only,) = await approval_rows(run_id)
    validator = _StubValidator({
        "usr": {"user_name": "u", "scope": ["user"]},
        "dev": {"user_name": "d", "scope": ["developer", "user", "a2a", "invoke"]},
        "adm": {"user_name": "a", "scope": ["admin"]},
    })
    monkeypatch.setattr(auth, "get_validator", lambda: validator)
    bare = FastAPI()
    bare.include_router(routes.router, prefix="/admin")
    calls = (
        ("GET", BASE, {}),
        ("GET", f"{BASE}/{only.id}", {}),
        ("POST", f"{BASE}/{only.id}/decision", {"json": {"decision": "approve"}}),
    )
    token = auth.current_claims.set(None)
    try:
        async with AsyncClient(transport=ASGITransport(app=bare), base_url="http://t") as c:
            for method, url, kwargs in calls:
                r = await c.request(method, url, **kwargs)
                assert r.status_code == 401, (method, url, r.status_code)
                for bearer in ("usr", "dev"):
                    r = await c.request(method, url,
                                        headers={"Authorization": f"Bearer {bearer}"},
                                        **kwargs)
                    assert r.status_code == 403, (method, url, bearer)
                    assert r.json() == {"detail": "Admin scope required"}
            await drain()
            assert (await get_one(only.id)).status == "waiting"
            assert fakes["first"].prompts == []
            r = await c.get(BASE, headers={"Authorization": "Bearer adm"})
            assert r.status_code == 200 and len(r.json()) == 1
    finally:
        auth.current_claims.reset(token)
