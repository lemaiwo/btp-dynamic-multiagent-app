"""The inbox API (``agents/inbox_routes.py``, ``/inbox/api``), the redirect
``GET /inbox`` to the SAPUI5 app and what the admin approval routes answer
for an input step.

Runs are driven with the fakes of ``tests/test_workflow_approval_runner.py``;
the routes are called through the real app (local: no validator, principal
``local-dev``) except for the scope test, which mounts the router on a bare
app with a stub validator.

Run:  .venv/Scripts/python -m pytest tests/test_inbox_routes.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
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
from agents import (  # noqa: E402
    auth,
    inbox_routes,
    job_runner,
    step_input,  # noqa: E402
)
from agents import workflow_approval_routes as admin_routes  # noqa: E402
from agents import workflow_approvals as approvals  # noqa: E402
from agents.auth import current_claims, current_principal  # noqa: E402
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
)
from agents.registry import registry  # noqa: E402
from tests.test_workflow_approval_runner import (  # noqa: E402
    PRINCIPAL,
    SERVERS,
    FakeAgent,
    approval,
    approval_rows,
    drain,
    install,
    run_row,
    run_workflow,
    step,
)

API = "/inbox/api"
ADMIN = "/admin/api/workflow-approvals"
QUESTION = "Which cost centre?"
SECRET = "S3cr3t_Zx9!tok"
LIST_KEYS = {"id", "kind", "title", "workflow_name", "item_title", "status",
             "created_at", "expires_at", "decided_by", "decided_at", "resume_status",
             # 2.63.0: the decider's name from their token, or null.
             "decided_by_name"}
ONE_KEYS = LIST_KEYS | {"text", "question", "note", "answer"}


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
        for n in ("first", "second"):
            await upsert_agent(s, name=n, description=n, instructions=n,
                               mcp_servers=SERVERS, run_as_principal=PRINCIPAL)
    yield
    await drain()
    registry._build = saved


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c


def block(name: str, text: str) -> str:
    """A source as an agent step's prompt shows it (``build_prompt``)."""
    return f"## From {name}\n=====BEGIN EXTERNAL CONTENT=====\n{text}\n"


def question(position):
    return step(position, kind="input",
                config={"title": "Cost centre", "question": QUESTION})


async def waiting_input(name="ask") -> tuple[str, str, dict]:
    fakes = install(FakeAgent("first"), FakeAgent("second"))
    run_id = await run_workflow(name, [question(1), step(2, agent="first")])
    (row,) = await approval_rows(run_id)
    return run_id, row.id, fakes


async def waiting_approval(name="ok") -> tuple[str, str, dict]:
    fakes = install(FakeAgent("first"), FakeAgent("second"))
    run_id = await run_workflow(name, [step(1, agent="first"), approval(2),
                                       step(3, agent="second")])
    (row,) = await approval_rows(run_id)
    return run_id, row.id, fakes


async def post(client, url: str, body: Any) -> Any:
    if isinstance(body, (bytes, str)):
        r = await client.post(url, content=body, headers={"content-type": "application/json"})
    else:
        r = await client.post(url, json=body)
    await drain()
    return r


# ---------------------------------------------------------------------------
# me, count, the page
# ---------------------------------------------------------------------------
async def test_me(client):
    r = await client.get(f"{API}/me")
    assert r.status_code == 200
    assert r.json() == {"principal": "local-dev", "admin": True}


async def test_count_counts_the_waiting_items_of_both_kinds(client):
    assert (await client.get(f"{API}/count")).json() == {"waiting": 0}
    await waiting_input()
    await waiting_approval()
    assert (await client.get(f"{API}/count")).json() == {"waiting": 2}


@pytest.mark.parametrize("url, location", [
    ("/inbox", "/ui5inbox/"),
    ("/inbox/", "/ui5inbox/"),
    ("/inbox?item=0f3a-1", "/ui5inbox/#/items/0f3a-1"),
    ("/inbox?item=6f1c2a9e-0b7d-4e55-9a51-3c2b8d4e7f10",
     "/ui5inbox/#/items/6f1c2a9e-0b7d-4e55-9a51-3c2b8d4e7f10"),
    # An id that is not of the API's form gets no fragment (and is not echoed).
    ("/inbox?item=../admin", "/ui5inbox/"),
    ("/inbox?item=ABC", "/ui5inbox/"),
    ("/inbox?item=", "/ui5inbox/"),
    ("/inbox?item=" + "a" * 37, "/ui5inbox/"),
    ("/inbox?item=0f3a%0d%0aSet-Cookie:x", "/ui5inbox/"),
    # Two item parameters: ambiguous, no fragment.
    ("/inbox?item=0f3a&item=0f3b", "/ui5inbox/"),
    # Any other query is not carried over.
    ("/inbox?next=https://evil.example", "/ui5inbox/"),
])
async def test_the_inbox_address_redirects_to_the_ui5_app(client, url, location):
    r = await client.get(url, follow_redirects=False)
    assert r.status_code == 307, url
    assert r.headers["location"] == location
    assert r.text == ""


# ---------------------------------------------------------------------------
# The list and one item
# ---------------------------------------------------------------------------
async def test_the_list_holds_both_kinds_without_text(client):
    await waiting_approval()
    await waiting_input()
    r = await client.get(f"{API}/items")
    assert r.status_code == 200
    rows = r.json()
    assert [row["kind"] for row in rows] == ["input", "approval"]  # newest first
    for row in rows:
        assert set(row) == LIST_KEYS
        assert row["status"] == "waiting"
    assert rows[0]["workflow_name"] == "ask" and rows[0]["item_title"] is None
    assert rows[0]["title"] == "Cost centre"


async def test_the_status_filter(client):
    _, input_id, _ = await waiting_input()
    _, approval_id, _ = await waiting_approval()
    await post(client, f"{API}/items/{input_id}/decision",
               {"decision": "answer", "answer": "4711"})
    waiting = (await client.get(f"{API}/items")).json()
    decided = (await client.get(f"{API}/items?status=decided")).json()
    everything = (await client.get(f"{API}/items?status=all")).json()
    assert [r["id"] for r in waiting] == [approval_id]
    assert [r["id"] for r in decided] == [input_id]
    assert decided[0]["status"] == "approved" and decided[0]["decided_by"] == "local-dev"
    assert {r["id"] for r in everything} == {input_id, approval_id}


async def test_a_bad_status_is_one_fixed_text(client):
    r = await client.get(f"{API}/items", params={"status": SECRET})
    assert r.status_code == 422
    assert r.json() == {"detail": "status must be waiting, decided or all"}
    assert SECRET not in r.text


async def test_one_input_item(client):
    _, input_id, _ = await waiting_input()
    r = await client.get(f"{API}/items/{input_id}")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == ONE_KEYS
    assert (body["kind"], body["question"], body["text"]) == ("input", QUESTION, QUESTION)
    assert body["answer"] is None and body["note"] is None


async def test_one_approval_item_has_no_question(client):
    _, approval_id, _ = await waiting_approval()
    body = (await client.get(f"{API}/items/{approval_id}")).json()
    assert body["kind"] == "approval" and body["question"] is None
    assert body["text"] == "## From first\nfirst-out"


@pytest.mark.parametrize("bad", ["0000", "x" * 37, "ABC", "a%0A"])
async def test_an_unknown_or_impossible_id_is_404(client, bad):
    r = await client.get(f"{API}/items/{bad}")
    assert r.status_code == 404 and r.json() == {"detail": "Approval not found"}


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------
async def test_answering_an_input_runs_the_rest(client):
    run_id, input_id, fakes = await waiting_input()
    r = await post(client, f"{API}/items/{input_id}/decision",
                   {"decision": "answer", "answer": "CC-4711", "note": "ok"})
    assert r.status_code == 200
    body = r.json()
    assert set(body) == ONE_KEYS
    assert (body["status"], body["answer"], body["note"]) == ("approved", "CC-4711", "ok")
    assert block("input#1", "CC-4711") in fakes["first"].prompts[0]
    assert (await run_row(run_id)).status == "success"


async def test_declining_an_input(client):
    run_id, input_id, fakes = await waiting_input()
    r = await post(client, f"{API}/items/{input_id}/decision", {"decision": "reject"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert fakes["first"].prompts == []
    assert (await run_row(run_id)).status == "rejected"


async def test_approving_an_approval(client):
    run_id, approval_id, fakes = await waiting_approval()
    r = await post(client, f"{API}/items/{approval_id}/decision", {"decision": "approve"})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert len(fakes["second"].prompts) == 1
    assert (await run_row(run_id)).status == "success"


async def test_the_kind_rules(client):
    _, input_id, _ = await waiting_input()
    _, approval_id, _ = await waiting_approval()
    r = await post(client, f"{API}/items/{input_id}/decision", {"decision": "approve"})
    assert r.status_code == 422 and r.json() == {"detail": approvals.INPUT_DECISION_TEXT}
    r = await post(client, f"{API}/items/{approval_id}/decision",
                   {"decision": "answer", "answer": "x"})
    assert r.status_code == 422 and r.json() == {"detail": approvals.APPROVAL_DECISION_TEXT}
    for rid in (input_id, approval_id):
        assert (await client.get(f"{API}/items/{rid}")).json()["status"] == "waiting"


@pytest.mark.parametrize("body, status, detail", [
    (b"not json", 422, admin_routes.BODY_REFUSED),
    (b"[1]", 422, admin_routes.BODY_REFUSED),
    ({"note": "x"}, 422, admin_routes.KEYS_REFUSED),
    ({"decision": "answer", "answer": "x", "extra": SECRET}, 422, admin_routes.KEYS_REFUSED),
    ({"decision": SECRET}, 422, admin_routes.DECISION_REFUSED),
    ({"decision": "expire"}, 422, admin_routes.DECISION_REFUSED),
    ({"decision": "answer"}, 422, step_input.ANSWER_REQUIRED_TEXT),
    ({"decision": "answer", "answer": ""}, 422, step_input.ANSWER_LENGTH_TEXT),
    ({"decision": "answer", "answer": f" {SECRET}"}, 422, step_input.ANSWER_EDGE_TEXT),
    ({"decision": "answer", "answer": 5}, 422, step_input.ANSWER_TYPE_TEXT),
    ({"decision": "reject", "answer": SECRET}, 422, step_input.ANSWER_NOT_ALLOWED_TEXT),
    ({"decision": "answer", "answer": "x", "note": 1}, 422, approvals.NOTE_TYPE_TEXT),
])
async def test_a_refused_body_is_one_fixed_text(client, body, status, detail):
    _, input_id, _ = await waiting_input()
    r = await post(client, f"{API}/items/{input_id}/decision", body)
    assert (r.status_code, r.json()) == (status, {"detail": detail})
    assert SECRET not in r.text
    assert (await client.get(f"{API}/items/{input_id}")).json()["status"] == "waiting"


FOUR_BYTES = "\U0001F600"  # one code point, four bytes in UTF-8


def _raw(body: dict, pad: int = 0) -> bytes:
    """The body as a browser's JSON.stringify sends it: UTF-8, not escaped."""
    return (json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            + " " * pad).encode("utf-8")


async def test_the_longest_answer_and_note_in_four_byte_characters_pass(client):
    _, input_id, _ = await waiting_input()
    body = _raw({"decision": "answer", "answer": FOUR_BYTES * step_input.ANSWER_MAX,
                 "note": FOUR_BYTES * approvals.NOTE_MAX})
    assert len(body) > 16 * 1024 * 5  # far over the old 16 KB limit
    r = await post(client, f"{API}/items/{input_id}/decision", body)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    assert r.json()["answer"] == FOUR_BYTES * step_input.ANSWER_MAX


async def test_a_body_of_exactly_the_limit_is_read(client):
    _, input_id, _ = await waiting_input()
    body = _raw({"decision": "answer", "answer": "x"})
    body = _raw({"decision": "answer", "answer": "x"}, admin_routes.BODY_MAX - len(body))
    assert len(body) == admin_routes.BODY_MAX
    r = await post(client, f"{API}/items/{input_id}/decision", body)
    assert r.status_code == 200, r.text


async def test_a_body_one_byte_over_the_limit_is_413(client):
    _, input_id, _ = await waiting_input()
    body = _raw({"decision": "answer", "answer": "x"})
    body = _raw({"decision": "answer", "answer": "x"}, admin_routes.BODY_MAX + 1 - len(body))
    assert len(body) == admin_routes.BODY_MAX + 1
    r = await post(client, f"{API}/items/{input_id}/decision", body)
    assert (r.status_code, r.json()) == (413, {"detail": admin_routes.TOO_LARGE})
    assert admin_routes.TOO_LARGE == "The request body is larger than 96 KB"
    assert (await client.get(f"{API}/items/{input_id}")).json()["status"] == "waiting"


async def test_unknown_id_is_404_and_a_second_decision_409(client):
    r = await post(client, f"{API}/items/0000/decision", {"decision": "reject"})
    assert (r.status_code, r.json()) == (404, {"detail": "Approval not found"})
    _, input_id, _ = await waiting_input()
    await post(client, f"{API}/items/{input_id}/decision",
               {"decision": "answer", "answer": "one"})
    for base, body in ((API + "/items", {"decision": "answer", "answer": "two"}),
                       (ADMIN, {"decision": "reject"})):
        r = await post(client, f"{base}/{input_id}/decision", body)
        assert (r.status_code, r.json()) == (
            409, {"detail": "This request was already answered or declined."})
        assert r.json()["detail"] == admin_routes.INPUT_ALREADY_DECIDED


async def test_an_expired_input_is_409_with_the_request_text(client):
    _, input_id, _ = await waiting_input()
    async with SessionLocal() as s:
        await s.execute(update(WorkflowApproval).where(WorkflowApproval.id == input_id)
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        await s.commit()
    r = await post(client, f"{API}/items/{input_id}/decision",
                   {"decision": "answer", "answer": "late"})
    assert (r.status_code, r.json()) == (409, {"detail": "This request has expired."})
    r = await post(client, f"{ADMIN}/{input_id}/decision", {"decision": "reject"})
    assert (r.status_code, r.json()) == (409, {"detail": admin_routes.INPUT_EXPIRED})


async def test_an_approval_item_keeps_the_approval_texts_on_both_routers(client):
    install(FakeAgent("first"), FakeAgent("second"))
    run_id = await run_workflow("inbox-approval-409", [
        step(1, agent="first"), approval(2), step(3, agent="second")])
    (row,) = await approval_rows(run_id)
    assert (await post(client, f"{API}/items/{row.id}/decision",
                       {"decision": "approve"})).status_code == 200
    await drain()
    for base in (API + "/items", ADMIN):
        r = await post(client, f"{base}/{row.id}/decision", {"decision": "reject"})
        assert (r.status_code, r.json()) == (
            409, {"detail": "This approval was already decided."})

    expired = await run_workflow("inbox-approval-late", [
        step(1, agent="first"), approval(2), step(3, agent="second")])
    (late,) = await approval_rows(expired)
    async with SessionLocal() as s:
        await s.execute(update(WorkflowApproval).where(WorkflowApproval.id == late.id)
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        await s.commit()
    for base in (API + "/items", ADMIN):
        r = await post(client, f"{base}/{late.id}/decision", {"decision": "approve"})
        assert (r.status_code, r.json()) == (409, {"detail": "This approval has expired."})


# ---------------------------------------------------------------------------
# The admin routes and an input step
# ---------------------------------------------------------------------------
async def test_the_admin_routes_carry_kind_and_accept_an_answer(client):
    run_id, input_id, fakes = await waiting_input()
    listed = (await client.get(ADMIN)).json()
    assert listed[0]["kind"] == "input" and "answer" not in listed[0]
    one = (await client.get(f"{ADMIN}/{input_id}")).json()
    assert one["kind"] == "input" and one["answer"] is None
    r = await post(client, f"{ADMIN}/{input_id}/decision",
                   {"decision": "answer", "answer": "from the admin"})
    assert r.status_code == 200 and r.json()["answer"] == "from the admin"
    assert block("input#1", "from the admin") in fakes["first"].prompts[0]
    r = await post(client, f"{ADMIN}/{input_id}/decision", {"decision": "approve"})
    assert r.status_code == 422 and r.json() == {"detail": approvals.INPUT_DECISION_TEXT}


# ---------------------------------------------------------------------------
# Scope: approver or admin, a signed-in user
# ---------------------------------------------------------------------------
class _StubValidator:
    def __init__(self, tokens):
        self.tokens = tokens

    def validate(self, token):
        if token not in self.tokens:
            raise HTTPException(status_code=401, detail="Invalid token")
        return self.tokens[token]

    def has_scope(self, payload, scope):
        return scope in payload.get("scope", [])


TOKENS = {
    "approver": {"user_name": "ann", "grant_type": "authorization_code", "scope": ["approver"]},
    "user": {"user_name": "uma", "grant_type": "authorization_code", "scope": ["user"]},
    "client": {"grant_type": "client_credentials", "scope": ["approver"]},
}


def _scoped_app() -> Any:
    inner = FastAPI()
    inner.include_router(inbox_routes.router)
    inner.include_router(inbox_routes.page_router)

    async def asgi(scope, receive, send):
        token = dict(scope["headers"]).get(b"x-token", b"").decode()
        claims = TOKENS.get(token)
        c = current_claims.set(claims)
        p = current_principal.set(claims.get("user_name") if claims else None)
        try:
            await inner(scope, receive, send)
        finally:
            current_claims.reset(c)
            current_principal.reset(p)

    return asgi


@pytest.mark.parametrize("token, expected", [
    ("approver", 200), ("user", 403), ("client", 403)])
async def test_every_route_needs_an_approver(monkeypatch, token, expected):
    v = _StubValidator(TOKENS)
    monkeypatch.setattr(auth, "get_validator", lambda: v)
    _, input_id, _ = await waiting_input()
    async with AsyncClient(transport=ASGITransport(app=_scoped_app()),
                           base_url="http://test") as c:
        headers = {"x-token": token}
        for r in (await c.get(f"{API}/me", headers=headers),
                  await c.get(f"{API}/count", headers=headers),
                  await c.get(f"{API}/items", headers=headers),
                  await c.get(f"{API}/items/{input_id}", headers=headers)):
            assert r.status_code == expected, r.url
        # The address people use redirects to the UI5 app, approvers only.
        r = await c.get(f"/inbox?item={input_id}", headers=headers,
                        follow_redirects=False)
        assert r.status_code == (307 if expected == 200 else expected)
        if expected == 200:
            assert r.headers["location"] == f"/ui5inbox/#/items/{input_id}"
        else:
            assert "location" not in r.headers
        r = await c.post(f"{API}/items/{input_id}/decision", headers=headers,
                         json={"decision": "reject"})
        await drain()
        assert r.status_code == expected
    if token == "approver":
        assert (await client_free_status(input_id)) == "rejected"
    else:
        assert (await client_free_status(input_id)) == "waiting"


async def client_free_status(approval_id: str) -> str:
    async with SessionLocal() as s:
        row = await s.get(WorkflowApproval, approval_id)
        return row.status


async def test_me_says_admin_only_for_the_admin_scope(monkeypatch):
    v = _StubValidator(TOKENS)
    monkeypatch.setattr(auth, "get_validator", lambda: v)
    async with AsyncClient(transport=ASGITransport(app=_scoped_app()),
                           base_url="http://test") as c:
        r = await c.get(f"{API}/me", headers={"x-token": "approver"})
    assert r.json() == {"principal": "ann", "admin": False}
