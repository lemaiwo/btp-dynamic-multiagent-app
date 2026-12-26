"""Connector library, task 2: ``/admin/api/connectors`` and what the agent
routes say and refuse about the ``agent_tools`` entries
(``agents/connectors/admin_routes.py``, ``agents/connectors/agent_links.py``).

Every refusal is a fixed text that repeats no value; the secret is never in
an answer (``has_secret``); ``share_tools`` of the agent payload is accepted
and ignored, the agent answers carry the derived column and ``offered_as``.
Renaming an agent an entry names points the entry at the new name; deleting
it is refused while any entry names it, ``?force=true`` or not.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_admin_routes.py -q
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

import app as app_module  # noqa: E402
from agents.connectors import admin_routes as routes  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatUserConnector,
    Connector,
    McpOAuthToken,
    SessionLocal,
    get_agent_by_name,
    init_db,
)

TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "11111111-2222-3333-4444-555555555555"
SECRET = "Zq7SecretMarker~value"
MARKER = "Zq7EchoMarker"
CONVERSATION = "99999999-0000-0000-0000-000000000000"
NOTES = [{"url": "builtin:sapnotes", "auth_mode": "none"}]
SENDING = [{"url": "builtin:ariba", "auth_mode": "destination",
            "oauth": {"destination": "ARIBA"}}]


def mail(slug: str = "work_mail", **extra: Any) -> dict[str, Any]:
    data = {"slug": slug, "type": "outlook_mail", "name": "Work mail", "description": "",
            "enabled": True, "audience": "everyone",
            "config": {"tenant": TENANT, "client_id": CLIENT, "allow_send": False},
            "secret": {"client_secret": SECRET}}
    data.update(extra)
    return data


def offer(slug: str, agent: str, **extra: Any) -> dict[str, Any]:
    data = {"slug": slug, "type": "agent_tools", "name": f"Tools of {agent}",
            "description": "", "enabled": True, "audience": "everyone",
            "config": {"agent": agent}}
    data.update(extra)
    return data


def agent_body(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "description": "d", "instructions": "i", "mcp_servers": NOTES,
            **extra}


def edit(answer: dict[str, Any], **changes: Any) -> dict[str, Any]:
    body = {key: answer[key] for key in ("name", "description", "enabled", "audience",
                                         "config")}
    body["expected_updated_at"] = answer["updated_at"]
    body.update(changes)
    return body


@pytest.fixture
async def client():
    await init_db()

    async def wipe() -> None:
        async with SessionLocal() as s:
            for model in (ChatConfirmation, ChatUserConnector, Connector, McpOAuthToken,
                          AgentConfig):
                await s.execute(delete(model))
            await s.commit()

    await wipe()
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c
    await wipe()


def no_secret(text: str) -> None:
    assert SECRET not in text and "client_secret" not in text and MARKER not in text


def no_value(text: str) -> None:
    """A refusal names the field (``secret.client_secret``), never a value."""
    assert SECRET not in text and MARKER not in text


# --- types and CRUD --------------------------------------------------------------------


async def test_the_types_route_lists_the_seven_types(client):
    r = await client.get("/admin/api/connectors/types")
    assert r.status_code == 200
    assert [t["type"] for t in r.json()] == [
        "mcp", "outlook_mail", "outlook_calendar", "gmail", "agent_tools", "teams", "sharepoint"]
    by_type = {t["type"]: t for t in r.json()}
    teams, files = by_type["teams"], by_type["sharepoint"]
    assert teams["label"] == "Microsoft Teams" and files["label"] == "SharePoint"
    assert [(f["key"], f["kind"]) for f in teams["fields"]] == [
        ("tenant", "text"), ("client_id", "guid"), ("allow_channel_read", "bool"),
        ("allow_channel_post", "bool"), ("allow_chats", "bool"), ("allow_chat_send", "bool"),
        ("teams", "guids"), ("client_secret", "text")]
    assert [(f["key"], f["kind"]) for f in files["fields"]] == [
        ("tenant", "text"), ("client_id", "guid"), ("allow_upload", "bool"), ("sites", "urls"),
        ("client_secret", "text")]
    assert teams["fields"][-1]["secret"] and files["fields"][-1]["required"]
    base = ["offline_access", "openid", "profile", "User.Read"]
    assert teams["scopes"] == [*base, "Team.ReadBasic.All", "Channel.ReadBasic.All"]
    assert files["scopes"] == [*base, "Sites.Read.All", "Files.Read.All"]
    assert teams["kind_by_auth"] == files["kind_by_auth"] == {"oauth2": "personal"}


async def test_a_teams_entry_is_stored_with_channel_reads_written_out(client):
    body = {**mail(slug="team_chat"), "type": "teams", "name": "Teams",
            "config": {"tenant": TENANT, "client_id": CLIENT, "allow_channel_post": True,
                       "teams": ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"]}}
    r = await client.post("/admin/api/connectors", json=body)
    assert r.status_code == 201, r.text
    no_secret(r.text)
    assert r.json()["config"] == {
        "tenant": TENANT, "client_id": CLIENT, "allow_channel_read": True,
        "allow_channel_post": True, "allow_chats": False, "allow_chat_send": False,
        "teams": ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"]}
    bad = {**body, "slug": "team_two",
           "config": {"tenant": TENANT, "client_id": CLIENT, "allow_chat_send": True}}
    r = await client.post("/admin/api/connectors", json=bad)
    assert r.status_code == 422
    assert r.json()["detail"] == "config.allow_chat_send: requires config.allow_chats"
    files = {**mail(slug="files"), "type": "sharepoint", "name": "Files",
             "config": {"tenant": TENANT, "client_id": CLIENT,
                        "sites": [f"https://contoso.sharepoint.com/sites/{MARKER}/"]}}
    r = await client.post("/admin/api/connectors", json=files)
    assert r.status_code == 422
    no_value(r.text)
    assert r.json()["detail"] == ("config.sites[0]: must be a SharePoint site URL "
                                  "(https://<tenant>.sharepoint.com/sites/<name>)")


async def test_create_answers_the_detail_without_the_secret(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://agents.example.com/")
    r = await client.post("/admin/api/connectors", json=mail())
    assert r.status_code == 201, r.text
    body = r.json()
    no_secret(r.text)
    assert body["has_secret"] is True and body["slug"] == "work_mail"
    assert body["redirect_uri"] == "https://agents.example.com/oauth/callback"
    assert body["users_enabled"] == 0 and body["problems"] == []
    assert (body["reloaded"], body["reload_failed"]) == (False, False)
    got = await client.get(f"/admin/api/connectors/{body['id']}")
    assert got.status_code == 200 and got.json()["redirect_uri"].endswith("/oauth/callback")
    no_secret(got.text)
    listed = (await client.get("/admin/api/connectors")).json()
    assert [set(item) for item in listed] == [{
        "id", "slug", "type", "name", "description", "enabled", "audience",
        "users_enabled", "updated_at", "problems"}]
    no_secret(json.dumps(listed))


async def test_every_refusal_is_a_fixed_text(client):
    assert (await client.post("/admin/api/connectors", json=mail())).status_code == 201
    r = await client.post("/admin/api/connectors", json=mail())
    assert (r.status_code, r.json()["detail"]) == (409, "a connector of this slug exists")
    r = await client.post("/admin/api/connectors", content=b"[1]",
                          headers={"content-type": "application/json"})
    assert (r.status_code, r.json()["detail"]) == (422, "body: must be an object")
    r = await client.post("/admin/api/connectors", content=b"{not json",
                          headers={"content-type": "application/json"})
    assert (r.status_code, r.json()["detail"]) == (422, "body: must be an object")
    r = await client.post("/admin/api/connectors", json={**mail("x2"), MARKER: 1})
    assert (r.status_code, r.json()["detail"]) == (
        422, "body: holds a key a connector does not have")
    r = await client.post("/admin/api/connectors", json=mail("x3", name=f"{MARKER}\u0007"))
    assert r.status_code == 422 and r.json()["detail"].startswith("name: ")
    no_secret(r.text)
    r = await client.post("/admin/api/connectors", json=mail("x4", secret=None))
    assert (r.status_code, r.json()["detail"]) == (
        422, "secret: required to enable this connector")
    r = await client.post("/admin/api/connectors", json=mail(MARKER))
    assert r.status_code == 422 and r.json()["detail"].startswith("slug: ")
    no_secret(r.text)
    big = mail("x6", description="a" * (70 * 1024))
    r = await client.post("/admin/api/connectors", json=big)
    assert r.status_code == 413


async def test_get_put_delete_of_an_unknown_id_are_404(client):
    for method in ("get", "delete"):
        r = await getattr(client, method)("/admin/api/connectors/no-such-id")
        assert (r.status_code, r.json()["detail"]) == (404, "No such connector")
    r = await client.put("/admin/api/connectors/no-such-id", json={
        "name": "n", "description": "", "enabled": False, "audience": "everyone",
        "config": {"tenant": TENANT, "client_id": CLIENT},
        "expected_updated_at": "2026-12-01T00:00:00Z"})
    assert (r.status_code, r.json()["detail"]) == (404, "No such connector")


async def test_put_needs_the_stamp_and_keeps_or_replaces_the_secret(client):
    created = (await client.post("/admin/api/connectors", json=mail())).json()
    url = f"/admin/api/connectors/{created['id']}"
    body = edit(created, name="Mail")
    del body["expected_updated_at"]
    r = await client.put(url, json=body)
    assert (r.status_code, r.json()["detail"]) == (
        409, "The connector was changed meanwhile: reload it")
    r = await client.put(url, json={**edit(created), "expected_updated_at": None})
    assert r.status_code == 409
    r = await client.put(url, json={**edit(created), "slug": "other"})
    assert (r.status_code, r.json()["detail"]) == (
        409, "The slug and type of a connector cannot change")
    r = await client.put(url, json={**edit(created), "type": "gmail"})
    assert r.status_code == 409
    stale = (datetime.fromisoformat(created["updated_at"].replace("Z", "+00:00"))
             - timedelta(seconds=5)).isoformat()
    r = await client.put(url, json=edit(created, expected_updated_at=stale))
    assert (r.status_code, r.json()["detail"]) == (
        409, "The connector was changed meanwhile: reload it")
    # Secret absent: kept.
    r = await client.put(url, json=edit(created, name="Mail"))
    assert r.status_code == 200, r.text
    changed = r.json()
    assert changed["name"] == "Mail" and changed["has_secret"] is True
    no_secret(r.text)
    async with SessionLocal() as s:
        assert await cs.secret_of(s, created["id"]) == {"client_secret": SECRET}
    # An object replaces it.
    r = await client.put(url, json=edit(changed, secret={"client_secret": "New~one"}))
    assert r.status_code == 200 and "New~one" not in r.text
    async with SessionLocal() as s:
        assert await cs.secret_of(s, created["id"]) == {"client_secret": "New~one"}
    r = await client.put(url, json=edit(r.json(), secret={"client_secret": f"{MARKER} x"}))
    assert r.status_code == 422 and r.json()["detail"].startswith("secret.client_secret: ")
    no_value(r.text)


async def test_delete_takes_enablement_pending_cards_and_an_unused_token(client):
    created = (await client.post("/admin/api/connectors", json=mail())).json()
    twin = (await client.post("/admin/api/connectors", json=mail("twin_mail"))).json()
    async with SessionLocal() as s:
        row = await cs.get_connector(s, created["id"])
        key = cs.sign_in_key_of(row)
        s.add(ChatUserConnector(principal="alice@example.com", connector_id=created["id"]))
        s.add(ChatConfirmation(conversation_id=CONVERSATION, principal="alice@example.com",
                               connector_id=created["id"], action="send_mail",
                               args_json="{}", digest="d" * 64,
                               expires_at=datetime.now(timezone.utc) + timedelta(hours=1)))
        s.add(McpOAuthToken(user_id="alice@example.com", server_key=key,
                            access_token="tok"))
        await s.commit()
    listed = {c["slug"]: c for c in (await client.get("/admin/api/connectors")).json()}
    assert listed["work_mail"]["users_enabled"] == 1
    r = await client.delete(f"/admin/api/connectors/{created['id']}")
    assert r.status_code == 204
    assert r.headers["X-OData-Reloaded"] == "false"
    async with SessionLocal() as s:
        assert (await s.execute(select(ChatUserConnector))).scalars().all() == []
        (card,) = (await s.execute(select(ChatConfirmation))).scalars().all()
        assert (card.status, card.outcome_code) == ("expired", "connector_removed")
        # The twin signs in under the same key: the token stays.
        assert len((await s.execute(select(McpOAuthToken))).scalars().all()) == 1
    assert (await client.delete(f"/admin/api/connectors/{twin['id']}")).status_code == 204
    async with SessionLocal() as s:
        assert (await s.execute(select(McpOAuthToken))).scalars().all() == []


async def test_problems_name_what_is_wrong_in_fixed_texts(client):
    await client.post("/admin/api/agents", json=agent_body("Mailer", mcp_servers=SENDING))
    await client.post("/admin/api/agents", json=agent_body("Expert", tier="advanced"))
    off = await client.post("/admin/api/connectors", json=mail("no_secret", enabled=False,
                                                                  secret=None))
    assert off.status_code == 201, off.text
    r = await client.post("/admin/api/connectors", json=offer("mailer", "Mailer",
                                                                enabled=False))
    assert r.status_code == 201, r.text
    r = await client.post("/admin/api/connectors", json=offer("expert", "Expert"))
    assert r.status_code == 422 and r.json()["detail"] == (
        "audience: must be advanced: the agent is of tier advanced")
    listed = {c["slug"]: c["problems"] for c in
              (await client.get("/admin/api/connectors")).json()}
    assert listed["no_secret"] == [routes.PROBLEM_SECRET]
    assert listed["mailer"] == [
        "an agent offered as a connector may not hold a builtin:ariba entry"]
    r = await client.post("/admin/api/connectors", json=offer("mailer_on", "Mailer"))
    assert r.status_code == 422
    assert r.json()["detail"] == ("config.agent: an agent offered as a connector may not "
                                  "hold a builtin:ariba entry")


# --- agents and their entries ----------------------------------------------------------


async def test_share_tools_in_the_agent_payload_is_accepted_and_ignored(client):
    r = await client.post("/admin/api/agents", json=agent_body("Lender", share_tools=True))
    assert r.status_code == 201, r.text
    assert r.json()["share_tools"] is False and r.json()["offered_as"] == []
    agent_id = r.json()["id"]
    r = await client.post("/admin/api/connectors", json=offer("lender", "Lender"))
    assert r.status_code == 201 and r.json()["reloaded"] is False  # no build in tests
    got = (await client.get(f"/admin/api/agents/{agent_id}")).json()
    assert got["share_tools"] is True and got["offered_as"] == ["lender"]
    r = await client.put(f"/admin/api/agents/{agent_id}",
                         json=agent_body("Lender", share_tools=False))
    assert r.status_code == 200 and r.json()["share_tools"] is True
    assert r.json()["offered_as"] == ["lender"]
    listed = {a["name"]: a for a in (await client.get("/admin/api/agents")).json()}
    assert listed["Lender"]["offered_as"] == ["lender"]


async def test_an_offered_agent_refuses_a_sending_entry_naming_the_connector(client):
    r = await client.post("/admin/api/agents", json=agent_body("Lender"))
    agent_id = r.json()["id"]
    await client.post("/admin/api/connectors", json=offer("lender", "Lender"))
    r = await client.put(f"/admin/api/agents/{agent_id}",
                         json=agent_body("Lender", mcp_servers=SENDING))
    assert r.status_code == 422
    assert r.json()["detail"] == (
        'mcp_servers: this agent\'s tools are offered as connector "lender": an agent '
        "offered as a connector may not hold a builtin:ariba entry")


async def test_renaming_an_agent_points_its_entries_at_the_new_name(client):
    r = await client.post("/admin/api/agents", json=agent_body("Lender"))
    agent_id = r.json()["id"]
    on = (await client.post("/admin/api/connectors", json=offer("lender", "Lender"))).json()
    off = (await client.post("/admin/api/connectors",
                             json=offer("lender_off", "Lender", enabled=False))).json()
    r = await client.put(f"/admin/api/agents/{agent_id}", json=agent_body("Lender Two"))
    assert r.status_code == 200, r.text
    assert r.json()["share_tools"] is True and r.json()["offered_as"] == ["lender"]
    for before in (on, off):
        after = (await client.get(f"/admin/api/connectors/{before['id']}")).json()
        assert after["config"] == {"agent": "Lender Two"}
        assert after["updated_at"] != before["updated_at"]
        # An admin tab still holding the old stamp reloads rather than saving
        # the old name back.
        r = await client.put(f"/admin/api/connectors/{before['id']}", json=edit(before))
        assert r.status_code == 409
    async with SessionLocal() as s:
        assert (await get_agent_by_name(s, "Lender Two")).share_tools == 1


async def test_deleting_an_agent_an_entry_names_is_refused_even_with_force(client):
    r = await client.post("/admin/api/agents", json=agent_body("Lender"))
    agent_id = r.json()["id"]
    entry = (await client.post("/admin/api/connectors",
                               json=offer("lender", "Lender", enabled=False))).json()
    for url in (f"/admin/api/agents/{agent_id}", f"/admin/api/agents/{agent_id}?force=true"):
        r = await client.delete(url)
        assert r.status_code == 409
        assert r.json()["detail"] == (
            "Agent 'Lender' is offered as connector(s) \"lender\": delete those connectors "
            "or point them at another agent first.")
    assert (await client.delete(f"/admin/api/connectors/{entry['id']}")).status_code == 204
    assert (await client.delete(f"/admin/api/agents/{agent_id}")).status_code == 204


async def test_an_agent_tools_entry_moves_the_mirror_on_every_write(client):
    await client.post("/admin/api/agents", json=agent_body("Lender"))
    entry = (await client.post("/admin/api/connectors", json=offer("lender", "Lender"))).json()

    async def shared() -> int:
        async with SessionLocal() as s:
            return (await get_agent_by_name(s, "Lender")).share_tools

    assert await shared() == 1
    r = await client.put(f"/admin/api/connectors/{entry['id']}",
                         json=edit(entry, enabled=False))
    assert r.status_code == 200 and await shared() == 0
    r = await client.put(f"/admin/api/connectors/{entry['id']}",
                         json=edit(r.json(), enabled=True))
    assert r.status_code == 200 and await shared() == 1
    assert (await client.delete(f"/admin/api/connectors/{entry['id']}")).status_code == 204
    assert await shared() == 0
