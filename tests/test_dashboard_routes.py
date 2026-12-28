"""The routes of saved dashboards: ``/chat/api/my/dashboards``
(``agents/webchat/dashboard_routes.py``) and ``dashboards`` of ``/chat/api/me``.

Same harness as ``tests/test_webchat_context.py``: the routers on a bare app
behind an ASGI wrapper that binds the principal (``x-test-user``) and, when the
``roles`` fixture installs a validator, the claims of a role (``x-test-role``).
Every refusal of the contract is checked in its order and exact text, and every
route answers another user's dashboard with 404.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_dashboard_routes.py -q
"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents import auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConversation,
    ChatFile,
    ChatUserAgent,
    SessionLocal,
    init_db,
)
from agents.validation_errors import install_validation_handler  # noqa: E402
from agents.webchat import dashboard_layout as dl  # noqa: E402
from agents.webchat import dashboard_routes as dr  # noqa: E402
from agents.webchat import dashboard_store as ds  # noqa: E402
from agents.webchat import my_routes, routes  # noqa: E402
from agents.webchat.dashboard import (  # noqa: E402
    DASHBOARD_MEDIA_TYPE,
    build_dashboard,
    validate_spec,
)
from agents.webchat.dashboard_models import ChatDashboard, ChatDashboardSnapshot  # noqa: E402

ALICE = "alice@example.com"
BOB = "bob@example.com"
API = "/chat/api"
URL = f"{API}/my/dashboards"
SECRET = "S3cr3t-value-xyz"
PROMPT = "Show the open tasks of the platform team this week."

NOT_FOUND = "No such dashboard"
FILE_NOT_FOUND = "No such file"
TOO_LARGE = "The request body is larger than 64 KB"
NOT_A_DASHBOARD = "The file is not a dashboard"
UNKNOWN_AGENT = "Unknown agent"
CANNOT = "This agent cannot refresh dashboards: "
LIMIT = "You can have at most 50 dashboards"
CHANGED = "The dashboard was changed meanwhile: reload it"
WIDGETS_RULE = "widgets: must list every widget once"
TITLE_RULE = "title: must be 1 to 120 characters on one line"
DESCRIPTION_RULE = "description: must be at most 300 characters on one line"
PROMPT_LENGTH = "refresh_prompt: must be 1 to 4,000 characters"
PROMPT_CONTROL = "refresh_prompt: control characters other than line feed and tab are not allowed"
STALE_RULE = "stale_after_minutes: must be a whole number from 5 to 10,080"
WRITES = "it can write, send or approve"

DATA = {"columns": ["month", "sales", "costs"],
        "rows": [["2026-01-01", 120, 80.5], ["2026-02-01", None, 90], ["2026-03-01", 140, 95]]}


def spec() -> dict[str, Any]:
    return {
        "title": "Q1 sales",
        "description": "Sales and costs per month.",
        "widgets": [
            {"type": "bar", "title": "Sales vs costs", "data": copy.deepcopy(DATA),
             "x": "month", "y": ["sales", "costs"], "unit": "EUR"},
            {"type": "kpi", "title": "Revenue", "value": 260, "delta": -4.5, "trend": [1, 2.5, 3]},
            {"type": "table", "title": "Raw data", "data": copy.deepcopy(DATA)},
        ],
    }


def wide_spec() -> dict[str, Any]:
    """Twelve tables of twenty columns: more than 200 contract properties."""
    columns = [f"c{k}" for k in range(20)]
    block = {"columns": columns, "rows": [list(range(20))]}
    return {"title": "Wide", "widgets": [
        {"type": "table", "title": f"T{i}", "data": copy.deepcopy(block)} for i in range(12)]}


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------
class FakeValidator:
    xsappname = "app!t1"

    def has_scope(self, payload, scope):
        scopes = payload.get("scope") or []
        return f"{self.xsappname}.{scope}" in scopes or scope in scopes


ROLES = {
    "user": {"user_name": "u", "scope": ["app!t1.user"]},
    "developer": {"user_name": "d", "scope": ["app!t1.user", "app!t1.developer"]},
}


def app() -> Any:
    inner = FastAPI()
    inner.include_router(routes.router)
    inner.include_router(my_routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        headers = dict(scope["headers"])
        user = headers.get(b"x-test-user", ALICE.encode()).decode()
        role = headers.get(b"x-test-role", b"user").decode()
        p = current_principal.set(user)
        j = current_jwt.set(f"jwt-of-{user}")
        c = auth.current_claims.set(ROLES[role])
        try:
            await inner(scope, receive, send)
        finally:
            auth.current_claims.reset(c)
            current_principal.reset(p)
            current_jwt.reset(j)

    return asgi


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app()), base_url="http://test") as c:
        yield c


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatDashboardSnapshot, ChatDashboard, ChatFile, ChatConversation,
                      ChatUserAgent, AgentConfig):
            await s.execute(delete(model))
        await s.commit()


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_DASHBOARDS", raising=False)
    await init_db()
    await wipe()
    yield
    await wipe()
    auth._validator, auth._validator_checked = saved


@pytest.fixture
def roles():
    """A validator, so the role of ``x-test-role`` counts (``user`` by default)."""
    auth._validator, auth._validator_checked = FakeValidator(), True


DEV = {"headers": {"x-test-role": "developer"}}


def as_user(user: str) -> dict[str, dict[str, str]]:
    return {"headers": {"x-test-user": user}}


def entry(url: str, **oauth: Any) -> dict[str, Any]:
    return {"url": url, "auth_mode": "destination", "oauth": {"destination": "D", **oauth}}


async def admin(name: str, *, tier: str = "basic", chat: bool = True, writes: bool = False,
                peers: tuple[str, ...] = ()) -> None:
    server = (entry("builtin:jira", allow_comment=True) if writes
              else {"url": "https://mcp.example.com/mcp", "auth_mode": "none"})
    async with SessionLocal() as s:
        s.add(AgentConfig(name=name, description="Admin agent.", instructions="secret",
                          mcp_url=server["url"], auth_mode=server["auth_mode"],
                          oauth_json=json.dumps(server["oauth"]) if "oauth" in server else None,
                          enabled=1, expose_chat=1 if chat else 0, tier=tier,
                          peers_json=json.dumps(list(peers))))
        await s.commit()


async def mine(principal: str, name: str, *, consults: tuple[str, ...] = (),
               deep: bool = False) -> str:
    async with SessionLocal() as s:
        row = ChatUserAgent(principal=principal, name=name, name_key=name.casefold(),
                            instructions="Be brief.", consults_json=json.dumps(list(consults)),
                            deep=1 if deep else 0)
        s.add(row)
        await s.commit()
        return row.id


async def dash_file(principal: str = ALICE, *, kind: str = "chat", raw: Any = None,
                    media_type: str = DASHBOARD_MEDIA_TYPE, data: bytes | None = None) -> str:
    if data is None:
        data = build_dashboard(validate_spec(raw if raw is not None else spec()))
    async with SessionLocal() as s:
        conv = ChatConversation(principal=principal, title="c", kind=kind)
        s.add(conv)
        await s.flush()
        row = ChatFile(conversation_id=conv.id, principal=principal, kind="generated",
                       name="x.dashboard.json", media_type=media_type, size=len(data), data=data)
        s.add(row)
        await s.commit()
        return row.id


async def file_conversation(fid: str) -> str:
    async with SessionLocal() as s:
        return (await s.execute(select(ChatFile.conversation_id)
                                .where(ChatFile.id == fid))).scalar_one()


def body(fid: str, **over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"file_id": fid, "agent_ref": "admin:reader",
                           "refresh_prompt": PROMPT}
    out.update(over)
    return out


async def saved(client: AsyncClient, **over: Any) -> dict[str, Any]:
    fid = await dash_file()
    res = await client.post(f"{URL}/from-file", json=body(fid, **over))
    assert res.status_code == 201, res.text
    return res.json()


@pytest.fixture
async def reader():
    await admin("reader")


def refused(res: Any, status: int, detail: str) -> None:
    assert res.status_code == status, res.text
    assert res.json() == {"detail": detail}


def shape(res: Any) -> list[dict[str, Any]]:
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    assert isinstance(detail, list) and detail
    assert SECRET not in res.text
    return detail


# ---------------------------------------------------------------------------
# POST /from-file
# ---------------------------------------------------------------------------
async def test_from_file_saves_the_chat_dashboard_with_snapshot_zero(client, reader) -> None:
    fid = await dash_file()
    res = await client.post(f"{URL}/from-file", json=body(fid))
    assert res.status_code == 201, res.text
    out = res.json()
    layout, _, data = dl.convert_v1(spec())
    assert out["snapshot"]["data"] == data
    assert out["layout"] == dl.read_layout(dl.layout_json(layout))
    assert out["title"] == "Q1 sales" == out["layout"]["title"]
    assert out["description"] == "Sales and costs per month."
    assert out["agent"] == {"ref": "admin:reader", "name": "reader", "usable": True}
    assert out["access"] == "basic" and out["refresh_prompt"] == PROMPT
    assert out["revision"] == 1 and out["refresh_mode"] == "manual"
    assert out["stale_after_minutes"] == 60 and out["stale"] is False
    assert out["refreshing"] is False and out["last_refresh_status"] == "never"
    assert out["last_refreshed_at"] is None and out["last_refresh_error"] is None
    assert out["created_at"].endswith("+00:00") and out["updated_at"].endswith("+00:00")
    assert out["snapshot"]["created_at"].endswith("+00:00")
    async with SessionLocal() as s:
        row = (await s.execute(select(ChatDashboard))).scalar_one()
    # The identity of the save is the caller's, never anything of the body.
    assert row.principal == ALICE
    assert row.source_conversation_id == await file_conversation(fid)


async def test_from_file_takes_the_options_and_cleans_the_title(client, reader) -> None:
    out = await saved(client, title="  Weekly \t sales\u200b  ", refresh_mode="on_open",
                      stale_after_minutes=5, refresh_prompt="line one\r\nline two\rthree")
    assert out["title"] == "Weekly sales" == out["layout"]["title"]
    assert out["refresh_mode"] == "on_open" and out["stale_after_minutes"] == 5
    assert out["refresh_prompt"] == "line one\nline two\nthree"
    # A fresh snapshot 0 is not stale.
    assert out["stale"] is False


async def test_from_file_by_a_developer_with_an_advanced_agent(client, roles) -> None:
    await admin("deep", tier="advanced")
    fid = await dash_file()
    res = await client.post(f"{URL}/from-file", json=body(fid, agent_ref="admin:deep"), **DEV)
    assert res.status_code == 201, res.text
    assert res.json()["access"] == "advanced"


async def test_from_file_413_first(client) -> None:
    big = {"file_id": "x" * 40, "extra": "y" * (64 * 1024)}
    res = await client.post(f"{URL}/from-file", content=json.dumps(big))
    refused(res, 413, TOO_LARGE)
    # Exactly at the cap is read; one byte more is refused.
    pad = 64 * 1024 - len(json.dumps({"file_id": "a", "p": ""}))
    at_cap = json.dumps({"file_id": "a", "p": "z" * pad})
    assert len(at_cap) == 64 * 1024
    shape(await client.post(f"{URL}/from-file", content=at_cap))
    refused(await client.post(f"{URL}/from-file", content=at_cap + " "), 413, TOO_LARGE)


@pytest.mark.parametrize("payload", [
    {"agent_ref": "admin:reader", "refresh_prompt": PROMPT},
    {"file_id": "f", "agent_ref": "admin:reader", "refresh_prompt": PROMPT, "principal": SECRET},
    {"file_id": 7, "agent_ref": "admin:reader", "refresh_prompt": PROMPT},
    {"file_id": "f" * 37, "agent_ref": "admin:reader", "refresh_prompt": PROMPT},
    {"file_id": "f", "agent_ref": "a" * 81, "refresh_prompt": PROMPT},
    {"file_id": "f", "agent_ref": "admin:reader", "refresh_prompt": PROMPT,
     "refresh_mode": "daily"},
    {"file_id": "f", "agent_ref": "admin:reader", "refresh_prompt": PROMPT,
     "stale_after_minutes": "60"},
    {"file_id": "f", "agent_ref": "admin:reader", "refresh_prompt": PROMPT,
     "stale_after_minutes": True},
    {"file_id": "f", "agent_ref": "admin:reader", "refresh_prompt": PROMPT, "title": None},
    {"file_id": "f", "agent_ref": None, "refresh_prompt": PROMPT},
    {"file_id": "f", "agent_ref": "admin:reader", "refresh_prompt": [SECRET]},
    [SECRET],
])
async def test_from_file_shape_422_before_the_file(client, payload) -> None:
    shape(await client.post(f"{URL}/from-file", json=payload))


@pytest.mark.parametrize("key", ["<img src=x onerror=alert(1)>", "secret_key_xyz", "title "])
async def test_a_refused_body_never_names_a_key_the_client_sent(client, reader, key) -> None:
    out = await saved(client)
    for res in (
        await client.post(f"{URL}/from-file", json={**body("f"), key: 1}),
        await client.patch(f"{URL}/{out['id']}", json={
            "expected_updated_at": out["updated_at"], key: 1}),
        await client.patch(f"{URL}/{out['id']}", json={
            "expected_updated_at": out["updated_at"], "widgets": [{"id": "w0", key: True}]}),
    ):
        detail = shape(res)
        assert key not in res.text
        locs = [item["loc"] for item in detail]
        assert ["body", "<unknown field>"] in locs or ["body", "widgets", 0,
                                                       "<unknown field>"] in locs
    # Known field names are kept.
    detail = shape(await client.post(f"{URL}/from-file", json={"file_id": 7}))
    assert {tuple(item["loc"]) for item in detail} == {
        ("body", "file_id"), ("body", "agent_ref"), ("body", "refresh_prompt")}


async def test_from_file_invalid_json_is_a_shape_422(client) -> None:
    shape(await client.post(f"{URL}/from-file", content=b'{"file_id": "' + SECRET.encode()))
    shape(await client.post(f"{URL}/from-file", content=b""))


async def test_from_file_404_for_a_file_that_is_not_the_callers_chat_file(client, reader) -> None:
    bobs = await dash_file(BOB)
    channel = await dash_file(kind="channel")
    for fid in ("0" * 36, bobs, channel):
        refused(await client.post(f"{URL}/from-file", json=body(fid)), 404, FILE_NOT_FOUND)
    # Bob can save his own.
    res = await client.post(f"{URL}/from-file", json=body(bobs), **as_user(BOB))
    assert res.status_code == 201, res.text


async def test_from_file_not_a_dashboard(client, reader) -> None:
    csv = await dash_file(media_type="text/csv", data=b"a,b\n1,2\n")
    broken = await dash_file(data=b'{"title": "x", "widgets": []}')
    garbage = await dash_file(data=b"\xff\xfe" + SECRET.encode())
    for fid in (csv, broken, garbage):
        refused(await client.post(f"{URL}/from-file", json=body(fid, title="")), 422,
                NOT_A_DASHBOARD)


async def test_from_file_too_many_columns_for_the_contract(client, reader) -> None:
    fid = await dash_file(raw=wide_spec())
    refused(await client.post(f"{URL}/from-file", json=body(fid)), 422,
            "This dashboard has too many columns to be saved")


@pytest.mark.parametrize("over, detail", [
    ({"title": ""}, TITLE_RULE),
    ({"title": " \t\n "}, TITLE_RULE),
    ({"title": "x" * 121}, TITLE_RULE),
    ({"title": "\U0001F600" * 61}, TITLE_RULE),
    ({"refresh_prompt": ""}, PROMPT_LENGTH),
    ({"refresh_prompt": " \n\t "}, PROMPT_LENGTH),
    ({"refresh_prompt": "x" * 4001}, PROMPT_LENGTH),
    ({"refresh_prompt": "a\x07b"}, PROMPT_CONTROL),
    ({"refresh_prompt": "a\x00b"}, PROMPT_CONTROL),
    ({"stale_after_minutes": 4}, STALE_RULE),
    ({"stale_after_minutes": 10_081}, STALE_RULE),
])
async def test_from_file_field_rules(client, reader, over, detail) -> None:
    fid = await dash_file()
    # A field rule comes before the agent check.
    refused(await client.post(f"{URL}/from-file", json=body(fid, agent_ref="admin:nope", **over)),
            422, detail)


async def test_from_file_field_rules_accept_the_bounds(client, reader) -> None:
    out = await saved(client, title="x" * 120, refresh_prompt="p" * 4000,
                      stale_after_minutes=10_080)
    assert out["title"] == "x" * 120 and out["stale_after_minutes"] == 10_080


async def test_from_file_unknown_agent(client, roles) -> None:
    await admin("deep", tier="advanced")
    await admin("hidden", chat=False)
    bobs = await mine(BOB, "Bobs helper")
    advanced_mine = await mine(ALICE, "Deep helper", deep=True)
    fid = await dash_file()
    for ref in ("admin:nope", "admin:deep", "admin:hidden", f"mine:{bobs}",
                f"mine:{advanced_mine}", "mine:0000", "orchestrator", "", "admin:"):
        refused(await client.post(f"{URL}/from-file", json=body(fid, agent_ref=ref)), 422,
                UNKNOWN_AGENT)


async def test_from_file_an_agent_that_cannot_refresh(client) -> None:
    await admin("writer", writes=True)
    await admin("front", peers=("writer",))
    helper = await mine(ALICE, "Helper", consults=("writer",))
    fid = await dash_file()
    cases = {"admin:writer": WRITES,
             "admin:front": "an agent it delegates to can write, send or approve",
             f"mine:{helper}": "an agent it consults can write, send or approve"}
    for ref, rule in cases.items():
        refused(await client.post(f"{URL}/from-file", json=body(fid, agent_ref=ref)), 422,
                CANNOT + rule)


async def test_the_orchestrator_cannot_refresh(client) -> None:
    """A body cannot name the orchestrator (``agent_ref`` is a string of the
    ``admin:`` / ``mine:`` form); the agent check itself refuses it."""
    token = current_principal.set(ALICE)
    try:
        with pytest.raises(HTTPException) as caught:
            await dr.choose_agent(ALICE, None)
    finally:
        current_principal.reset(token)
    assert caught.value.status_code == 422
    assert caught.value.detail == CANNOT + "it is the orchestrator"


async def test_from_file_the_limit(client, reader) -> None:
    await admin("writer", writes=True)
    async with SessionLocal() as s:
        for i in range(ds.MAX_DASHBOARDS):
            await ds.create(s, ALICE, title=f"D{i}", description=None, agent_ref="admin:reader",
                            access="basic", refresh_prompt="p", contract={"type": "object"},
                            layout={"version": 2, "title": "t", "widgets": []},
                            refresh_mode="manual", stale_after_minutes=60,
                            source_conversation_id=None, first_data=None)
    fid = await dash_file()
    # The agent rule comes before the limit.
    refused(await client.post(f"{URL}/from-file", json=body(fid, agent_ref="admin:writer")), 422,
            CANNOT + WRITES)
    refused(await client.post(f"{URL}/from-file", json=body(fid)), 422, LIMIT)
    # Bob has his own limit.
    bobs = await dash_file(BOB)
    assert (await client.post(f"{URL}/from-file", json=body(bobs), **as_user(BOB))
            ).status_code == 201


# ---------------------------------------------------------------------------
# GET /agents
# ---------------------------------------------------------------------------
async def test_agents_lists_exactly_the_eligible_agents(client, roles) -> None:
    await admin("beta")
    await admin("Alpha")
    await admin("writer", writes=True)
    await admin("front", peers=("writer",))
    await admin("hidden", chat=False)
    await admin("deep", tier="advanced")
    helper = await mine(ALICE, "helper", consults=("beta",))
    await mine(ALICE, "consulter", consults=("writer",))
    # No usable consult: no way to data in a refresh (final fix round).
    await mine(ALICE, "lonely")
    await mine(ALICE, "consults the hidden", consults=("hidden",))
    deep_mine = await mine(ALICE, "Deep one", consults=("beta",), deep=True)
    await mine(BOB, "bobs", consults=("beta",))
    res = await client.get(f"{URL}/agents")
    assert res.status_code == 200
    assert res.json() == [
        {"ref": "admin:Alpha", "name": "Alpha", "kind": "admin", "tier": "basic"},
        {"ref": "admin:beta", "name": "beta", "kind": "admin", "tier": "basic"},
        {"ref": f"mine:{helper}", "name": "helper", "kind": "mine", "tier": "basic"},
    ]
    dev = (await client.get(f"{URL}/agents", **DEV)).json()
    assert [a["ref"] for a in dev] == ["admin:Alpha", "admin:beta", "admin:deep",
                                       f"mine:{deep_mine}", f"mine:{helper}"]
    assert dev[2]["tier"] == "advanced" and dev[3]["tier"] == "advanced"


# ---------------------------------------------------------------------------
# GET / and GET /{id}
# ---------------------------------------------------------------------------
async def test_the_list_is_the_callers_newest_first(client, reader) -> None:
    first = await saved(client, title="First")
    second = await saved(client, title="Second")
    bobs = await dash_file(BOB)
    assert (await client.post(f"{URL}/from-file", json=body(bobs, title="Bobs"),
                              **as_user(BOB))).status_code == 201
    res = await client.get(URL)
    assert res.status_code == 200
    listing = res.json()
    assert [d["id"] for d in listing] == [second["id"], first["id"]]
    assert set(listing[0]) == {"id", "title", "description", "agent", "refresh_mode",
                               "refreshing", "last_refreshed_at", "last_refresh_status",
                               "last_refresh_error", "updated_at"}
    assert [d["title"] for d in (await client.get(URL, **as_user(BOB))).json()] == ["Bobs"]


async def test_a_summary_names_the_agent_and_says_whether_it_is_usable(client) -> None:
    await admin("reader")
    helper = await mine(ALICE, "Helper", consults=("reader",))
    on_admin = await saved(client)
    on_mine = await saved(client, agent_ref=f"mine:{helper}")
    async with SessionLocal() as s:
        await s.execute(delete(ChatUserAgent))
        row = (await s.execute(select(AgentConfig).where(AgentConfig.name == "reader"))
               ).scalar_one()
        row.enabled = 0
        await s.commit()
    agents = {d["id"]: d["agent"] for d in (await client.get(URL)).json()}
    assert agents[on_admin["id"]] == {"ref": "admin:reader", "name": "reader", "usable": False}
    assert agents[on_mine["id"]] == {"ref": f"mine:{helper}", "name": None, "usable": False}


async def test_get_one_and_404s(client, reader) -> None:
    out = await saved(client)
    res = await client.get(f"{URL}/{out['id']}")
    assert res.status_code == 200 and res.json() == out
    for did, who in ((out["id"], BOB), ("0" * 36, ALICE), ("not-an-id!", ALICE),
                     ("A" * 36, ALICE)):
        refused(await client.get(f"{URL}/{did}", **as_user(who)), 404, NOT_FOUND)


async def test_stale_says_an_on_open_dashboard_needs_a_refresh(client, reader) -> None:
    out = await saved(client, refresh_mode="on_open", stale_after_minutes=5)
    assert out["stale"] is False
    async with SessionLocal() as s:
        snap = (await s.execute(select(ChatDashboardSnapshot))).scalar_one()
        snap.created_at = datetime.now(timezone.utc) - timedelta(minutes=6)
        await s.commit()
    assert (await client.get(f"{URL}/{out['id']}")).json()["stale"] is True
    async with SessionLocal() as s:
        await s.execute(delete(ChatDashboardSnapshot))
        await s.commit()
    again = (await client.get(f"{URL}/{out['id']}")).json()
    assert again["stale"] is True and again["snapshot"] is None


UNREADABLE = "This dashboard cannot be shown in this version."


@pytest.mark.parametrize("stored", [
    '{"version": 3, "title": "Later", "widgets": []}',
    "not json " + SECRET,
    '{"version": 2, "title": 5, "widgets": []}',
    "[]",
])
async def test_an_unreadable_stored_layout_is_422_never_500(client, reader, caplog, stored) -> None:
    out = await saved(client)
    other = await saved(client, title="Other")
    async with SessionLocal() as s:
        row = await s.get(ChatDashboard, out["id"])
        row.layout_json = stored
        await s.commit()
    url = f"{URL}/{out['id']}"
    refused(await client.get(url), 422, UNREADABLE)
    stamp = (await client.get(URL)).json()
    stamp = next(d["updated_at"] for d in stamp if d["id"] == out["id"])
    for patch in ({"expected_updated_at": stamp, "title": "x"},
                  {"expected_updated_at": stamp,
                   "widgets": [{"id": w["id"], "hidden": True}
                               for w in out["layout"]["widgets"]]}):
        refused(await client.patch(url, json=patch), 422, UNREADABLE)
    # A refresh is refused the same way: nothing runs over a layout it cannot read.
    refused(await client.post(f"{url}/refresh"), 422, UNREADABLE)
    # Another user still gets the usual 404 first.
    refused(await client.get(url, **as_user(BOB)), 404, NOT_FOUND)
    # Nothing was written: the stored layout is not replaced by an empty one.
    async with SessionLocal() as s:
        row = await s.get(ChatDashboard, out["id"])
        assert row.layout_json == stored and row.revision == 1
    # The list shows it from its row; the others are unaffected; it can be deleted.
    listing = {d["id"]: d for d in (await client.get(URL)).json()}
    assert listing[out["id"]]["title"] == "Q1 sales"
    assert listing[out["id"]]["updated_at"] == stamp
    assert (await client.get(f"{URL}/{other['id']}")).status_code == 200
    assert (await client.delete(url)).status_code == 204
    refused(await client.get(url), 404, NOT_FOUND)
    assert out["id"] not in {d["id"] for d in (await client.get(URL)).json()}
    assert SECRET not in "\n".join(r.getMessage() for r in caplog.records
                                   if not r.name.startswith(("aiosqlite", "sqlalchemy")))


# ---------------------------------------------------------------------------
# PATCH /{id}
# ---------------------------------------------------------------------------
async def test_patch_changes_the_dashboard_and_its_layout(client, reader) -> None:
    await admin("other")
    out = await saved(client)
    ids = [w["id"] for w in out["layout"]["widgets"]]
    res = await client.patch(f"{URL}/{out['id']}", json={
        "expected_updated_at": out["updated_at"], "title": " New   title ",
        "description": "Now with\nmore", "refresh_prompt": "Again\r\nplease",
        "refresh_mode": "on_open", "stale_after_minutes": 30, "agent_ref": "admin:other",
        "widgets": [{"id": ids[2], "hidden": True}, {"id": ids[0], "hidden": False},
                    {"id": ids[1], "hidden": False}]})
    assert res.status_code == 200, res.text
    new = res.json()
    assert new["title"] == "New title" == new["layout"]["title"]
    assert new["description"] == "Now with more" == new["layout"]["description"]
    assert new["refresh_prompt"] == "Again\nplease"
    assert new["refresh_mode"] == "on_open" and new["stale_after_minutes"] == 30
    assert new["agent"] == {"ref": "admin:other", "name": "other", "usable": True}
    assert [w["id"] for w in new["layout"]["widgets"]] == [ids[2], ids[0], ids[1]]
    assert [w["hidden"] for w in new["layout"]["widgets"]] == [True, False, False]
    assert new["revision"] == 2 and new["updated_at"] != out["updated_at"]
    assert new["snapshot"] == out["snapshot"]
    # A widget keeps everything but its place and hidden.
    kept = {k: v for k, v in out["layout"]["widgets"][2].items() if k != "hidden"}
    assert {k: v for k, v in new["layout"]["widgets"][0].items() if k != "hidden"} == kept


async def test_patch_clears_the_description(client, reader) -> None:
    out = await saved(client)
    for value in (None, "  "):
        res = await client.patch(f"{URL}/{out['id']}", json={
            "expected_updated_at": out["updated_at"], "description": value})
        assert res.status_code == 200, res.text
        out = res.json()
        assert out["description"] is None and "description" not in out["layout"]


async def test_patch_compares_stamps_as_instants(client, reader) -> None:
    out = await saved(client)
    stamp = datetime.fromisoformat(out["updated_at"]).astimezone(
        timezone(timedelta(hours=2))).isoformat()
    res = await client.patch(f"{URL}/{out['id']}",
                             json={"expected_updated_at": stamp, "title": "Moved"})
    assert res.status_code == 200, res.text


async def test_patch_refusals_in_order(client, roles) -> None:
    await admin("reader")
    await admin("deep", tier="advanced")
    await admin("writer", writes=True)
    out = await saved(client)
    did, stamp = out["id"], out["updated_at"]
    url = f"{URL}/{did}"
    ids = [w["id"] for w in out["layout"]["widgets"]]
    # 413 before anything.
    refused(await client.patch(url, content=json.dumps(
        {"expected_updated_at": stamp, "x": "y" * (64 * 1024)})), 413, TOO_LARGE)
    # Shape before 404: a missing, naive or unreadable stamp, an unknown key.
    for bad in ({"title": "x"}, {"expected_updated_at": "2026-12-27T10:00:00"},
                {"expected_updated_at": SECRET}, {"expected_updated_at": 5},
                {"expected_updated_at": stamp, "contract": {}},
                {"expected_updated_at": stamp, "widgets": [{"id": "w0"}]},
                {"expected_updated_at": stamp, "title": None},
                {"expected_updated_at": stamp, "agent_ref": None}):
        shape(await client.patch(f"{URL}/{'0' * 36}", json=bad))
    # 404 before 409.
    old = "2020-01-01T00:00:00+00:00"
    refused(await client.patch(f"{URL}/{'0' * 36}", json={"expected_updated_at": old}), 404,
            NOT_FOUND)
    refused(await client.patch(url, json={"expected_updated_at": stamp}, **as_user(BOB)), 404,
            NOT_FOUND)
    # 409 before the widgets rule.
    refused(await client.patch(url, json={"expected_updated_at": old, "widgets": []}), 409,
            CHANGED)
    # The widgets rule before the field rules.
    for widgets in ([], [{"id": i, "hidden": False} for i in ids[:2]],
                    [{"id": i, "hidden": False} for i in ids + [ids[0]]],
                    [{"id": i, "hidden": False} for i in ids[:2] + ["zz"]],
                    [{"id": i, "hidden": False} for i in ids[:2] + [ids[0]]]):
        refused(await client.patch(url, json={"expected_updated_at": stamp, "widgets": widgets,
                                              "title": ""}), 422, WIDGETS_RULE)
    # The field rules before the agent.
    for over, detail in (({"title": ""}, TITLE_RULE),
                         ({"description": "d" * 301}, DESCRIPTION_RULE),
                         ({"refresh_prompt": "\x01"}, PROMPT_CONTROL),
                         ({"refresh_prompt": ""}, PROMPT_LENGTH),
                         ({"stale_after_minutes": 0}, STALE_RULE)):
        refused(await client.patch(url, json={"expected_updated_at": stamp,
                                              "agent_ref": "admin:nope", **over}), 422, detail)
    # A basic caller cannot pick an advanced agent; nobody a writer.
    refused(await client.patch(url, json={"expected_updated_at": stamp,
                                          "agent_ref": "admin:deep"}), 422, UNKNOWN_AGENT)
    refused(await client.patch(url, json={"expected_updated_at": stamp,
                                          "agent_ref": "admin:writer"}), 422, CANNOT + WRITES)
    # Nothing was written by any refusal.
    after = (await client.get(url)).json()
    assert after == out
    # A developer's advanced agent makes the dashboard advanced.
    res = await client.patch(url, json={"expected_updated_at": stamp, "agent_ref": "admin:deep"},
                             **DEV)
    assert res.status_code == 200, res.text
    assert res.json()["access"] == "advanced"


async def test_patch_with_a_stamp_from_before_a_refresh_claim_is_409(client, reader) -> None:
    out = await saved(client)
    async with SessionLocal() as s:
        assert await ds.claim_refresh(s, ALICE, out["id"]) is not None
    refused(await client.patch(f"{URL}/{out['id']}", json={
        "expected_updated_at": out["updated_at"], "title": "x"}), 409, CHANGED)
    fresh = (await client.get(f"{URL}/{out['id']}")).json()
    assert fresh["refreshing"] is True
    res = await client.patch(f"{URL}/{out['id']}", json={
        "expected_updated_at": fresh["updated_at"], "title": "x"})
    assert res.status_code == 200, res.text


async def test_a_second_patch_with_the_same_stamp_is_409(client, reader) -> None:
    out = await saved(client)
    first = await client.patch(f"{URL}/{out['id']}", json={
        "expected_updated_at": out["updated_at"], "title": "One"})
    assert first.status_code == 200
    refused(await client.patch(f"{URL}/{out['id']}", json={
        "expected_updated_at": out["updated_at"], "title": "Two"}), 409, CHANGED)


# ---------------------------------------------------------------------------
# DELETE /{id}
# ---------------------------------------------------------------------------
async def test_delete(client, reader) -> None:
    out = await saved(client)
    other = await saved(client)
    refused(await client.delete(f"{URL}/{out['id']}", **as_user(BOB)), 404, NOT_FOUND)
    refused(await client.delete(f"{URL}/not-an-id!"), 404, NOT_FOUND)
    res = await client.delete(f"{URL}/{out['id']}")
    assert res.status_code == 204 and res.content == b""
    refused(await client.get(f"{URL}/{out['id']}"), 404, NOT_FOUND)
    refused(await client.delete(f"{URL}/{out['id']}"), 404, NOT_FOUND)
    async with SessionLocal() as s:
        left = (await s.execute(select(ChatDashboardSnapshot.dashboard_id))).scalars().all()
    assert left == [other["id"]]


# ---------------------------------------------------------------------------
# Owner isolation, the switch, /me, the log
# ---------------------------------------------------------------------------
async def test_another_users_dashboard_is_404_on_every_route(client, reader) -> None:
    out = await saved(client)
    url = f"{URL}/{out['id']}"
    bob = as_user(BOB)
    assert (await client.get(URL, **bob)).json() == []
    refused(await client.get(url, **bob), 404, NOT_FOUND)
    refused(await client.patch(url, json={"expected_updated_at": out["updated_at"],
                                          "title": "Mine now"}, **bob), 404, NOT_FOUND)
    refused(await client.delete(url, **bob), 404, NOT_FOUND)
    assert (await client.get(url)).json() == out


async def test_the_switch(client, reader, monkeypatch) -> None:
    out = await saved(client)
    fid = await dash_file()
    assert (await client.get(f"{API}/me")).json()["dashboards"] is True
    for value in ("1", "false", " 0", ""):
        monkeypatch.setenv("CHAT_DASHBOARDS", value)
        assert (await client.get(f"{API}/me")).json()["dashboards"] is True
    monkeypatch.setenv("CHAT_DASHBOARDS", "0")
    assert (await client.get(f"{API}/me")).json()["dashboards"] is False
    url = f"{URL}/{out['id']}"
    for res in (await client.get(URL), await client.get(f"{URL}/agents"),
                await client.post(f"{URL}/from-file", json=body(fid)),
                await client.post(f"{URL}/from-file", content="x" * (70 * 1024)),
                await client.get(url),
                await client.patch(url, json={"expected_updated_at": out["updated_at"]}),
                await client.delete(url)):
        refused(res, 404, "Not Found")
    monkeypatch.delenv("CHAT_DASHBOARDS")
    assert (await client.get(url)).status_code == 200


async def test_no_title_prompt_or_value_in_the_log(client, reader, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    fid = await dash_file()
    out = (await client.post(f"{URL}/from-file", json=body(
        fid, title=f"Title {SECRET}", refresh_prompt=f"Prompt {SECRET}"))).json()
    await client.patch(f"{URL}/{out['id']}", json={
        "expected_updated_at": out["updated_at"], "title": f"Other {SECRET}",
        "refresh_prompt": f"Again {SECRET}"})
    await client.post(f"{URL}/from-file", json=body(fid, title=f"\x07{SECRET}" * 99))
    await client.post(f"{URL}/from-file", json=body(SECRET[:30], agent_ref=SECRET))
    # The app's own log lines (the database driver's DEBUG echo of bound
    # parameters is a library's, off in production).
    text = "\n".join(r.getMessage() for r in caplog.records
                     if not r.name.startswith(("aiosqlite", "sqlalchemy")))
    assert SECRET[:12] not in text
    assert "Q1 sales" not in text and "Sales vs costs" not in text



async def test_a_personal_agent_without_a_usable_consult_is_refused(client, reader) -> None:
    """In a refresh a personal agent's consults are its only way to data
    (final fix round): saving or switching to one without is refused."""
    lonely = await mine(ALICE, "Lonely")
    fid = await dash_file()
    refused(await client.post(f"{URL}/from-file", json=body(fid, agent_ref=f"mine:{lonely}")),
            422, CANNOT + "it consults no agent that is available")
    out = await saved(client)
    refused(await client.patch(f"{URL}/{out['id']}", json={
        "expected_updated_at": out["updated_at"], "agent_ref": f"mine:{lonely}"}),
        422, CANNOT + "it consults no agent that is available")
