"""The decider's name next to the user id (2.63.0, ``decided_by_name``).

The name is read from the deciding user's validated token claims
(``agents.auth.display_name`` over ``current_claims``), never from the request
body, and stored by the decision's own conditional UPDATE. An expiry (no
person) and a late decision store none.

Runs are driven with the fakes of ``tests/test_workflow_approval_runner.py``;
the routes are called through the real app (local: no validator, so a bearer
token is read unverified and its claims are bound as on CF).

Run:  .venv/Scripts/python -m pytest tests/test_workflow_approval_decider_name.py -q
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, text, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

import agents.workflow_runner as wr  # noqa: E402
import app as app_module  # noqa: E402
from agents import job_runner  # noqa: E402
from agents import workflow_approvals as approvals  # noqa: E402
from agents.auth import NAME_MAX, current_claims, display_name  # noqa: E402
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
    decide_workflow_approval,
    get_workflow_approval,
    init_db,
    upsert_agent,
)
from agents.registry import registry  # noqa: E402
from agents.text_units import cut_utf16, utf16_units  # noqa: E402
from tests.test_workflow_approval_runner import (  # noqa: E402
    PRINCIPAL,
    SERVERS,
    FakeAgent,
    approval,
    approval_rows,
    drain,
    install,
    run_workflow,
    step,
)

ADMIN = "/admin/api/workflow-approvals"
INBOX = "/inbox/api"
CLAIMS = {"user_uuid": "u-4711", "user_name": "jan.peeters", "origin": "sap.default",
          "given_name": "Jan", "family_name": "Peeters", "email": "jan@example.com"}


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


def bearer(claims: dict) -> dict[str, str]:
    """An unsigned token: without a validator (local) the app reads its claims."""
    return {"Authorization": "Bearer " + jwt.encode(claims, key=None, algorithm="none")}


async def waiting_approval(name="ok") -> tuple[str, str]:
    install(FakeAgent("first"), FakeAgent("second"))
    run_id = await run_workflow(name, [step(1, agent="first"), approval(2),
                                       step(3, agent="second")])
    (row,) = await approval_rows(run_id)
    return run_id, row.id


async def waiting_input(name="ask") -> tuple[str, str]:
    install(FakeAgent("first"), FakeAgent("second"))
    run_id = await run_workflow(name, [
        step(1, kind="input", config={"title": "Cost centre", "question": "Which?"}),
        step(2, agent="first"),
    ])
    (row,) = await approval_rows(run_id)
    return run_id, row.id


async def stored(approval_id: str) -> WorkflowApproval:
    async with SessionLocal() as s:
        return await get_workflow_approval(s, approval_id)


async def decide_as(claims, approval_id, decision="approve", principal="admin@example.com",
                    **kwargs):
    marker = current_claims.set(claims)
    try:
        answer = await approvals.decide(approval_id, decision, principal, **kwargs)
    finally:
        current_claims.reset(marker)
    await drain()
    return answer


# ---------------------------------------------------------------------------
# display_name: the one reading of the claims
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("claims, expected", [
    ({"given_name": "Jan", "family_name": "Peeters"}, "Jan Peeters"),
    ({"given_name": "  Jan ", "family_name": " Peeters  "}, "Jan Peeters"),
    ({"given_name": "Jan"}, "Jan"),
    ({"family_name": "Peeters"}, "Peeters"),
    ({"given_name": "", "family_name": "Peeters"}, "Peeters"),
    ({"name": "Jan Peeters"}, "Jan Peeters"),
    # given / family win over name.
    ({"given_name": "Jan", "family_name": "Peeters", "name": "Other"}, "Jan Peeters"),
    # Blank parts fall back to name.
    ({"given_name": "  ", "family_name": "", "name": " Jan P. "}, "Jan P."),
    # No e-mail fallback, and the user name is no name either.
    ({"email": "jan@example.com", "user_name": "jan"}, None),
    ({}, None),
    (None, None),
    ("not claims", None),
    # A value that is not text is ignored.
    ({"given_name": 7, "family_name": ["x"], "name": {"a": 1}}, None),
    ({"given_name": 7, "name": "Jan"}, "Jan"),
    # Control and format characters are removed, not kept or replaced.
    ({"given_name": "Ja\u0000n", "family_name": "Pee\u202eters\u200b"}, "Jan Peeters"),
    ({"given_name": "\x1b[31m", "family_name": "\u2028"}, "[31m"),
    ({"name": "\ud800Jan\r\n"}, "Jan"),
    ({"given_name": "\u200b", "family_name": "\t", "name": "Jan"}, "Jan"),
    # Inner text is kept as given.
    ({"given_name": "Anne-Marie", "family_name": "van der Berg"}, "Anne-Marie van der Berg"),
    ({"given_name": "José", "family_name": "Müller"}, "José Müller"),
])
def test_display_name(claims, expected):
    assert display_name(claims) == expected


def test_display_name_is_cut_to_255_and_trimmed_after_the_cut():
    assert NAME_MAX == 255
    long_name = display_name({"given_name": "a" * 300})
    assert long_name == "a" * 255
    # A cut that ends on the space between the parts leaves no trailing space.
    edge = display_name({"given_name": "b" * 254, "family_name": "Peeters"})
    assert edge == "b" * 254


# HANA's NVARCHAR(255) counts UTF-16 code units: a character outside the BMP
# (an emoji, CJK Extension B) is two of them. 255 code points of those would
# make the decision's UPDATE fail on HANA every time.
EMOJI = "\U0001f600"
EXT_B = "\U00020000"


def test_display_name_cuts_at_255_utf16_units():
    assert display_name({"name": EMOJI * 200}) == EMOJI * 127
    assert display_name({"given_name": EXT_B * 300}) == EXT_B * 127
    assert display_name({"name": "\u00e9" * 300}) == "\u00e9" * 255  # BMP: one unit each
    assert display_name({"name": "a" * 254 + EMOJI}) == "a" * 254  # never half a pair
    assert display_name({"name": "a" * 253 + EMOJI + "z"}) == "a" * 253 + EMOJI
    # Trimmed after the cut: a cut that ends on the space between the parts.
    assert display_name({"given_name": EMOJI * 127, "family_name": "Peeters"}) == EMOJI * 127
    for name in (EMOJI * 200, "x" * 300, "a" * 254 + EMOJI):
        assert utf16_units(display_name({"name": name})) <= 255


@pytest.mark.parametrize("text, units, expected", [
    ("", 5, ""),
    ("abc", 5, "abc"),
    ("abcdef", 3, "abc"),
    (EMOJI * 3, 5, EMOJI * 2),
    (EMOJI * 3, 6, EMOJI * 3),
    ("a" + EMOJI, 2, "a"),
    ("a" + EMOJI, 0, ""),
])
def test_cut_utf16(text, units, expected):
    assert cut_utf16(text, units) == expected
    assert utf16_units(cut_utf16(text, units)) <= units


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def test_the_column_is_nullable_and_last():
    cols = list(WorkflowApproval.__table__.columns)
    assert cols[-1].name == "decided_by_name"
    assert cols[-1].nullable and cols[-1].server_default is None
    assert cols[-1].type.length == 255


async def test_the_decision_stores_the_name_in_the_same_statement():
    _, approval_id = await waiting_approval()
    async with SessionLocal() as s:
        assert await decide_workflow_approval(
            s, approval_id, decision="rejected", decided_by="u-1",
            decided_by_name="Jan Peeters", note=None)
    async with SessionLocal() as s:
        # A second decision is refused and changes neither the id nor the name.
        assert not await decide_workflow_approval(
            s, approval_id, decision="approved", decided_by="u-2",
            decided_by_name="Somebody Else", note=None)
    row = await stored(approval_id)
    assert (row.decided_by, row.decided_by_name) == ("u-1", "Jan Peeters")
    assert row.to_dict()["decided_by_name"] == "Jan Peeters"


async def test_the_storage_cuts_a_long_name_and_stores_none_without_one():
    _, one = await waiting_approval("a")
    _, two = await waiting_approval("b")
    async with SessionLocal() as s:
        assert await decide_workflow_approval(s, one, decision="rejected", decided_by="u",
                                              decided_by_name="n" * 400, note=None)
        assert await decide_workflow_approval(s, two, decision="rejected", decided_by="u",
                                              note=None)
    assert (await stored(one)).decided_by_name == "n" * 255
    assert (await stored(two)).decided_by_name is None


async def test_the_storage_cuts_at_255_utf16_units_too():
    """The last gate: a caller that did not use display_name still fits HANA."""
    _, approval_id = await waiting_approval()
    async with SessionLocal() as s:
        assert await decide_workflow_approval(
            s, approval_id, decision="rejected", decided_by="u",
            decided_by_name=EMOJI * 200, note=None)
    assert (await stored(approval_id)).decided_by_name == EMOJI * 127


async def test_an_older_table_gets_the_column_at_start():
    """``_ensure_column`` adds it to a table made before 2.63.0 (SQLite here)."""
    await init_db()
    async with SessionLocal() as s:
        await s.execute(text("ALTER TABLE workflow_approvals DROP COLUMN decided_by_name"))
        await s.commit()
    await init_db()
    async with SessionLocal() as s:
        cols = {row[1] for row in (await s.execute(
            text("PRAGMA table_info(workflow_approvals)"))).fetchall()}
    assert "decided_by_name" in cols


# ---------------------------------------------------------------------------
# decide(): the name from the bound claims
# ---------------------------------------------------------------------------
async def test_decide_takes_the_name_from_the_bound_claims():
    _, approval_id = await waiting_approval()
    answer = await decide_as(CLAIMS, approval_id, principal="u-4711")
    assert answer["decided_by"] == "u-4711"
    assert answer["decided_by_name"] == "Jan Peeters"
    assert (await stored(approval_id)).decided_by_name == "Jan Peeters"


async def test_decide_answers_an_input_with_the_name():
    _, approval_id = await waiting_input()
    answer = await decide_as({"name": "An Approver"}, approval_id, "answer",
                             principal="u-1", answer="4711")
    assert (answer["status"], answer["decided_by_name"]) == ("approved", "An Approver")


async def test_without_claims_or_names_the_name_is_none():
    _, one = await waiting_approval("a")
    _, two = await waiting_approval("b")
    assert (await decide_as(None, one, "reject"))["decided_by_name"] is None
    assert (await decide_as({"user_name": "x", "email": "x@example.com"},
                            two, "reject"))["decided_by_name"] is None


async def test_without_a_principal_no_name_is_stored():
    _, approval_id = await waiting_approval()
    answer = await decide_as(CLAIMS, approval_id, "reject", principal=None)
    assert answer["decided_by"] is None and answer["decided_by_name"] is None


async def test_a_late_decision_expires_without_a_name():
    _, approval_id = await waiting_approval()
    async with SessionLocal() as s:
        await s.execute(update(WorkflowApproval)
                        .where(WorkflowApproval.id == approval_id)
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()
    with pytest.raises(approvals.ApprovalExpired):
        await decide_as(CLAIMS, approval_id, "approve")
    row = await stored(approval_id)
    assert (row.status, row.decided_by, row.decided_by_name) == ("expired", None, None)


async def test_the_expiry_pass_stores_no_name():
    _, approval_id = await waiting_approval()
    marker = current_claims.set(CLAIMS)  # whatever is bound, the pass is nobody
    try:
        assert await approvals.expire_due(
            datetime.now(timezone.utc) + timedelta(days=30)) == 1
    finally:
        current_claims.reset(marker)
    await drain()
    row = await stored(approval_id)
    assert (row.status, row.decided_by_name) == ("expired", None)


async def test_the_name_is_never_logged(caplog):
    _, approval_id = await waiting_approval()
    # INFO: the database driver's DEBUG lines echo statement parameters.
    caplog.set_level(logging.INFO)
    await decide_as({"given_name": "Zyxwq", "family_name": "Qwvut"}, approval_id,
                    "reject", principal="u-77")
    assert "Zyxwq" not in caplog.text and "Qwvut" not in caplog.text
    assert f"Workflow approval {approval_id} decided: reject by u-77" in caplog.text


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------
async def test_the_inbox_answers_the_name_everywhere(client):
    _, approval_id = await waiting_approval()
    r = await client.post(f"{INBOX}/items/{approval_id}/decision",
                          json={"decision": "approve"}, headers=bearer(CLAIMS))
    await drain()
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["decided_by"], body["decided_by_name"]) == ("u-4711", "Jan Peeters")
    one = (await client.get(f"{INBOX}/items/{approval_id}")).json()
    assert one["decided_by_name"] == "Jan Peeters"
    (listed,) = (await client.get(f"{INBOX}/items?status=decided")).json()
    assert listed["decided_by_name"] == "Jan Peeters"


async def test_a_name_in_the_body_is_refused_not_stored(client):
    _, approval_id = await waiting_approval()
    r = await client.post(f"{INBOX}/items/{approval_id}/decision",
                          json={"decision": "approve", "decided_by_name": "Forged"},
                          headers=bearer(CLAIMS))
    assert r.status_code == 422
    assert "Forged" not in r.text
    row = await stored(approval_id)
    assert (row.status, row.decided_by_name) == ("waiting", None)


async def test_the_admin_routes_and_the_run_detail_answer_the_name(client):
    run_id, approval_id = await waiting_approval()
    r = await client.post(f"{ADMIN}/{approval_id}/decision",
                          json={"decision": "reject"},
                          headers=bearer({"user_uuid": "u-9", "name": "An Admin"}))
    await drain()
    assert r.status_code == 200, r.text
    assert (r.json()["decided_by"], r.json()["decided_by_name"]) == ("u-9", "An Admin")
    assert (await client.get(f"{ADMIN}/{approval_id}")).json()["decided_by_name"] == "An Admin"
    (listed,) = (await client.get(f"{ADMIN}?status=all")).json()
    assert listed["decided_by_name"] == "An Admin"
    detail = (await client.get(f"/admin/api/workflow-runs/{run_id}")).json()
    assert detail["approvals"][0]["decided_by_name"] == "An Admin"


async def test_a_waiting_item_answers_a_null_name(client):
    _, approval_id = await waiting_approval()
    assert (await client.get(f"{INBOX}/items/{approval_id}")).json()["decided_by_name"] is None
    assert (await client.get(f"{ADMIN}/{approval_id}")).json()["decided_by_name"] is None
