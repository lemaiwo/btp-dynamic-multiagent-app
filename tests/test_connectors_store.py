"""Connector library, task 1: the catalogue store (``agents/connectors/store.py``)
on the three new tables of HANA schema generation 22.

What later tasks build on: CRUD with ``expected_updated_at``, the secret that
no read path selects, a user's enablement with its limit of 10, the
``share_tools`` mirror (1 exactly while an enabled ``agent_tools`` entry names
the agent) and the reach rule of an agent save (``check_connector_reach``, in
storage and in the admin update route).

Run:  .venv/Scripts/python -m pytest tests/test_connectors_store.py -q
"""

from __future__ import annotations

import asyncio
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

from sqlalchemy import delete, select  # noqa: E402

from agents.connectors import store as cs  # noqa: E402
from agents.connectors.config import ConnectorConfigError  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatUserConnector,
    Connector,
    McpOAuthToken,
    SessionLocal,
    StaleRow,
    init_db,
    upsert_agent,
)

TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "11111111-2222-3333-4444-555555555555"
SECRET = "S3cr3t~value.xyz"
ALICE = "alice@example.com"
BOB = "bob@example.com"
ADMIN = "admin@example.com"
CONVERSATION = "99999999-0000-0000-0000-000000000000"
NOTES = [{"url": "builtin:sapnotes", "auth_mode": "none"}]
HANA = [{"url": "builtin:hana", "auth_mode": "destination",
         "oauth": {"systems": [{"name": "systemdb", "destination": "HANA_SYS"}]}}]


def mail(slug: str = "work_mail", **extra: Any) -> dict[str, Any]:
    data = {"slug": slug, "type": "outlook_mail", "name": "Work mail", "description": "",
            "enabled": True, "audience": "everyone",
            "config": {"tenant": TENANT, "client_id": CLIENT, "allow_send": True},
            "secret": {"client_secret": SECRET}}
    data.update(extra)
    return data


def tools(slug: str, agent: str, **extra: Any) -> dict[str, Any]:
    data = {"slug": slug, "type": "agent_tools", "name": f"Tools of {agent}",
            "description": "Notes", "enabled": True, "audience": "everyone",
            "config": {"agent": agent}}
    data.update(extra)
    return data


def edit(row: Connector, **changes: Any) -> dict[str, Any]:
    data = {"name": row.name, "description": row.description, "enabled": bool(row.enabled),
            "audience": row.audience, "config": json.loads(row.config_json)}
    data.update(changes)
    return data


@pytest.fixture(autouse=True)
async def clean_db() -> Any:
    await init_db()

    async def wipe() -> None:
        async with SessionLocal() as s:
            for model in (ChatConfirmation, ChatUserConnector, Connector, McpOAuthToken,
                          AgentConfig):
                await s.execute(delete(model))
            await s.commit()

    await wipe()
    yield
    await wipe()


async def add_agent(name: str, servers: list | None = None, **kw: Any) -> None:
    async with SessionLocal() as s:
        await upsert_agent(s, name=name, description="d", instructions="i",
                           mcp_servers=servers or NOTES, **kw)


async def create(data: dict[str, Any]) -> Connector:
    async with SessionLocal() as s:
        return await cs.create_connector(s, data, principal=ADMIN)


async def share_of(name: str) -> int:
    async with SessionLocal() as s:
        row = (await s.execute(select(AgentConfig).where(AgentConfig.name == name))).scalar_one()
        return row.share_tools


# ---------------------------------------------------------------------------
# Create, read, the secret
# ---------------------------------------------------------------------------
async def test_create_stores_the_cleaned_entry() -> None:
    row = await create(mail())
    assert len(row.id) == 36 and row.slug == "work_mail" and row.type == "outlook_mail"
    assert json.loads(row.config_json) == {"tenant": TENANT, "client_id": CLIENT,
                                           "allow_send": True}
    assert row.enabled == 1 and row.audience == "everyone"
    assert row.created_by == ADMIN and row.updated_by == ADMIN
    assert row.has_secret == 1


async def test_the_secret_is_never_in_a_dict_an_export_or_a_plain_read() -> None:
    row = await create(mail())
    answer = cs.to_dict(row)
    export = cs.to_export(row)
    assert answer["has_secret"] is True and export["has_secret"] is True
    for out in (answer, export):
        assert SECRET not in json.dumps(out, default=str)
        assert "secret" not in out and "secret_json" not in out
    assert set(export) == {"slug", "type", "name", "description", "enabled", "audience",
                           "config", "has_secret"}
    assert "id" in answer and "updated_at" in answer
    async with SessionLocal() as s:
        listed = await cs.list_connectors(s)
        got = await cs.get_connector(s, row.id)
        # A plain read does not load the column at all: touching it raises
        # instead of quietly loading the secret.
        for read in (listed[0], got):
            with pytest.raises(Exception):
                _ = read.secret_json
        assert await cs.secret_of(s, row.id) == {"client_secret": SECRET}
        assert await cs.secret_of(s, "nope") is None


async def test_slug_is_unique() -> None:
    await create(mail())
    with pytest.raises(cs.ConnectorConflict) as info:
        await create(mail(name="Other"))
    assert str(info.value) == "a connector of this slug exists"


async def test_create_runs_every_field_rule() -> None:
    with pytest.raises(ConnectorConfigError, match=r"^type: "):
        await create(mail(type="teams"))
    with pytest.raises(ConnectorConfigError, match=r"^config\.tenant: "):
        await create(mail(config={"tenant": "common", "client_id": CLIENT}))
    with pytest.raises(ConnectorConfigError, match=r"^name: "):
        await create(mail(name=""))
    with pytest.raises(ConnectorConfigError) as info:
        await create({**mail(), "LEAKzz": 1})
    assert str(info.value) == "body: holds a key a connector does not have"
    with pytest.raises(ConnectorConfigError) as info:
        await create({k: v for k, v in mail().items() if k != "audience"})
    assert str(info.value) == "audience: required"


async def test_an_entry_that_needs_a_secret_is_enabled_only_with_one() -> None:
    with pytest.raises(ConnectorConfigError) as info:
        await create({k: v for k, v in mail().items() if k != "secret"})
    assert str(info.value) == "secret: required to enable this connector"
    row = await create({**{k: v for k, v in mail().items() if k != "secret"}, "enabled": False})
    assert row.has_secret == 0 and row.enabled == 0


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------
async def test_update_with_the_stamp_and_a_stale_stamp() -> None:
    row = await create(mail())
    async with SessionLocal() as s:
        updated = await cs.update_connector(
            s, row.id, edit(row, name="Renamed"), principal=BOB,
            expected_updated_at=row.updated_at)
    assert updated.name == "Renamed" and updated.updated_by == BOB
    assert cs.to_dict(updated)["updated_at"] != cs.to_dict(row)["updated_at"]
    async with SessionLocal() as s:
        with pytest.raises(StaleRow):
            await cs.update_connector(s, row.id, edit(row, name="Again"), principal=BOB,
                                      expected_updated_at=row.updated_at)
    # The stamp as a client sends it back: the ISO text of the answer.
    async with SessionLocal() as s:
        again = await cs.update_connector(
            s, row.id, edit(updated, name="Third"), principal=BOB,
            expected_updated_at=cs.to_dict(updated)["updated_at"])
    assert again.name == "Third"
    async with SessionLocal() as s:
        assert await cs.update_connector(s, "missing", edit(row), principal=BOB) is None


async def test_slug_and_type_never_change() -> None:
    row = await create(mail())
    async with SessionLocal() as s:
        for key, value in (("slug", "work_mail"), ("type", "gmail")):
            with pytest.raises(cs.ConnectorConflict) as info:
                await cs.update_connector(s, row.id, {**edit(row), key: value}, principal=BOB)
            assert str(info.value) == "The slug and type of a connector cannot change"


async def test_secret_absent_keeps_an_object_replaces() -> None:
    row = await create(mail())
    async with SessionLocal() as s:
        await cs.update_connector(s, row.id, edit(row, description="kept"), principal=BOB)
        assert await cs.secret_of(s, row.id) == {"client_secret": SECRET}
    async with SessionLocal() as s:
        await cs.update_connector(s, row.id, {**edit(row), "secret": None}, principal=BOB)
        assert await cs.secret_of(s, row.id) == {"client_secret": SECRET}
    async with SessionLocal() as s:
        await cs.update_connector(s, row.id, {**edit(row), "secret": {"client_secret": "new"}},
                                  principal=BOB)
        assert await cs.secret_of(s, row.id) == {"client_secret": "new"}


async def test_a_secret_the_new_config_does_not_need_is_dropped(monkeypatch) -> None:
    monkeypatch.setenv("MCP_URL_ALLOWLIST", ".example.com")
    manual = {"authorize_url": "https://login.example.com/a",
              "token_url": "https://login.example.com/t", "client_id": "app"}
    row = await create({"slug": "arc1", "type": "mcp", "name": "ARC-1", "description": "",
                        "enabled": True, "audience": "advanced",
                        "config": {"url": "https://mcp.example.com/mcp", "auth_mode": "oauth2",
                                   "oauth": manual},
                        "secret": {"client_secret": SECRET}})
    assert row.has_secret == 1
    async with SessionLocal() as s:
        updated = await cs.update_connector(
            s, row.id, edit(row, config={"url": "https://mcp.example.com/mcp",
                                         "auth_mode": "oauth2", "oauth": {"dcr": True}}),
            principal=BOB)
        assert updated.has_secret == 0
        assert await cs.secret_of(s, row.id) is None
    async with SessionLocal() as s:
        with pytest.raises(ConnectorConfigError) as info:
            await cs.update_connector(
                s, row.id, {**edit(updated), "secret": {"client_secret": "x"}}, principal=BOB)
    assert str(info.value) == "secret: this connector takes no secret"


# ---------------------------------------------------------------------------
# Users' enablement
# ---------------------------------------------------------------------------
async def test_enable_and_disable_for_a_user() -> None:
    row = await create(mail())
    async with SessionLocal() as s:
        assert await cs.set_user_enabled(s, ALICE, row.id, True, advanced=False) is True
    async with SessionLocal() as s:
        # Twice is the same as once.
        assert await cs.set_user_enabled(s, ALICE, row.id, True, advanced=False) is True
        assert await cs.user_enabled_ids(s, ALICE) == {row.id}
        assert await cs.user_enabled_ids(s, BOB) == set()
        assert await cs.users_enabled_count(s, row.id) == 1
    async with SessionLocal() as s:
        assert await cs.set_user_enabled(s, ALICE, row.id, False, advanced=False) is False
        assert await cs.user_enabled_ids(s, ALICE) == set()


async def test_a_user_cannot_enable_what_they_may_not_see() -> None:
    advanced = await create(mail("adv_mail", audience="advanced"))
    off = await create(mail("off_mail", enabled=False))
    async with SessionLocal() as s:
        for connector_id in (advanced.id, off.id, "missing"):
            with pytest.raises(cs.ConnectorNotFound) as info:
                await cs.set_user_enabled(s, ALICE, connector_id, True, advanced=False)
            assert str(info.value) == "No such connector"
        assert await cs.set_user_enabled(s, ALICE, advanced.id, True, advanced=True) is True


async def test_the_limit_of_ten() -> None:
    rows = [await create(mail(f"m{i}")) for i in range(11)]
    for row in rows[:10]:
        async with SessionLocal() as s:
            await cs.set_user_enabled(s, ALICE, row.id, True, advanced=False)
    async with SessionLocal() as s:
        with pytest.raises(cs.EnableLimit) as info:
            await cs.set_user_enabled(s, ALICE, rows[10].id, True, advanced=False)
    assert str(info.value) == "You can enable at most 10 connectors"
    # Every enablement row counts, also of an entry the admin switched off
    # (else switching entries off and on lets a user hold more than ten)...
    async with SessionLocal() as s:
        await cs.update_connector(s, rows[0].id, edit(rows[0], enabled=False), principal=ADMIN)
    async with SessionLocal() as s:
        with pytest.raises(cs.EnableLimit):
            await cs.set_user_enabled(s, ALICE, rows[10].id, True, advanced=False)
    # ...and the user can always remove it, though the entry is no longer offered.
    async with SessionLocal() as s:
        assert await cs.set_user_enabled(s, ALICE, rows[0].id, False, advanced=False) is False
    async with SessionLocal() as s:
        assert await cs.set_user_enabled(s, ALICE, rows[10].id, True, advanced=False) is True
        assert rows[0].id not in await cs.user_enabled_ids(s, ALICE)


async def test_removing_what_was_never_enabled_and_is_not_offered_is_404() -> None:
    off = await create(mail("off_mail", enabled=False))
    adv = await create(mail("adv_mail", audience="advanced"))
    async with SessionLocal() as s:
        for connector_id in (off.id, adv.id, "missing"):
            with pytest.raises(cs.ConnectorNotFound):
                await cs.set_user_enabled(s, ALICE, connector_id, False, advanced=False)
        # Offered and not enabled: removing is a no-op, not a 404.
        visible = await create(mail("visible_mail"))
        assert await cs.set_user_enabled(s, ALICE, visible.id, False, advanced=False) is False


async def test_the_limit_holds_for_concurrent_enables() -> None:
    rows = [await create(mail(f"c{i}")) for i in range(12)]
    for row in rows[:9]:
        async with SessionLocal() as s:
            await cs.set_user_enabled(s, ALICE, row.id, True, advanced=False)

    async def enable(row: Connector) -> str:
        async with SessionLocal() as s:
            try:
                await cs.set_user_enabled(s, ALICE, row.id, True, advanced=False)
                return "ok"
            except cs.EnableLimit:
                return "limit"

    outcomes = await asyncio.gather(*(enable(row) for row in rows[9:]))
    assert sorted(outcomes) == ["limit", "limit", "ok"]
    async with SessionLocal() as s:
        assert len(await cs.user_enabled_ids(s, ALICE)) == 10


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------
async def test_delete_takes_rows_confirmations_and_an_unused_sign_in() -> None:
    row = await create(mail())
    key = cs.sign_in_key_of(row)
    async with SessionLocal() as s:
        await cs.set_user_enabled(s, ALICE, row.id, True, advanced=False)
        now = datetime.now(timezone.utc)
        for status in ("pending", "done"):
            s.add(ChatConfirmation(
                principal=ALICE, conversation_id=CONVERSATION, connector_id=row.id,
                action="mail_send", args_json="{}", digest="d" * 64, status=status,
                expires_at=now + timedelta(minutes=30)))
        s.add(McpOAuthToken(user_id=ALICE, server_key=key, access_token="tok"))
        s.add(McpOAuthToken(user_id=ALICE, server_key="https://other.example.com/mcp",
                            access_token="tok"))
        await s.commit()
    async with SessionLocal() as s:
        assert await cs.delete_connector(s, row.id) is True
        assert await cs.delete_connector(s, row.id) is False
    async with SessionLocal() as s:
        assert (await s.execute(select(ChatUserConnector))).first() is None
        states = {(c.status, c.outcome_code)
                  for c in (await s.execute(select(ChatConfirmation))).scalars()}
        assert states == {("expired", "connector_removed"), ("done", None)}
        keys = {t.server_key for t in (await s.execute(select(McpOAuthToken))).scalars()}
        assert keys == {"https://other.example.com/mcp"}


async def test_delete_keeps_a_sign_in_another_entry_shares() -> None:
    first = await create(mail())
    await create({"slug": "work_cal", "type": "outlook_calendar", "name": "Calendar",
                  "description": "", "enabled": True, "audience": "everyone",
                  "config": {"tenant": TENANT, "client_id": CLIENT},
                  "secret": {"client_secret": SECRET}})
    key = cs.sign_in_key_of(first)
    async with SessionLocal() as s:
        s.add(McpOAuthToken(user_id=ALICE, server_key=key, access_token="tok"))
        await s.commit()
    async with SessionLocal() as s:
        await cs.delete_connector(s, first.id)
    async with SessionLocal() as s:
        assert (await s.execute(select(McpOAuthToken))).first() is not None


async def test_delete_keeps_a_sign_in_an_admin_agent_uses(monkeypatch) -> None:
    monkeypatch.setenv("MCP_URL_ALLOWLIST", ".example.com")
    url = "https://mcp.example.com/mcp"
    row = await create({"slug": "arc1", "type": "mcp", "name": "ARC-1", "description": "",
                        "enabled": True, "audience": "everyone",
                        "config": {"url": url, "auth_mode": "oauth2", "oauth": {"dcr": True}}})
    await add_agent("abap", [{"url": url, "auth_mode": "oauth2", "oauth": {"dcr": True}}])
    key = cs.sign_in_key_of(row)
    async with SessionLocal() as s:
        s.add(McpOAuthToken(user_id=ALICE, server_key=key, access_token="tok"))
        await s.commit()
    async with SessionLocal() as s:
        await cs.delete_connector(s, row.id)
    async with SessionLocal() as s:
        assert (await s.execute(select(McpOAuthToken))).first() is not None


# ---------------------------------------------------------------------------
# agent_tools, the share_tools mirror and the reach rule
# ---------------------------------------------------------------------------
async def test_agent_tools_needs_an_existing_agent() -> None:
    with pytest.raises(ConnectorConfigError) as info:
        await create(tools("notes", "nobody"))
    assert str(info.value) == "config.agent: no admin agent of this name"


async def test_the_share_tools_mirror() -> None:
    await add_agent("helper")
    await add_agent("other")
    assert await share_of("helper") == 0
    row = await create(tools("notes", "helper"))
    assert (await share_of("helper"), await share_of("other")) == (1, 0)
    async with SessionLocal() as s:
        row = await cs.update_connector(s, row.id, edit(row, enabled=False), principal=ADMIN)
    assert await share_of("helper") == 0
    async with SessionLocal() as s:
        row = await cs.update_connector(s, row.id, edit(row, enabled=True,
                                                         config={"agent": "other"}),
                                        principal=ADMIN)
    assert (await share_of("helper"), await share_of("other")) == (0, 1)
    second = await create(tools("notes2", "other"))
    async with SessionLocal() as s:
        await cs.delete_connector(s, row.id)
    # Another enabled entry still names the agent.
    assert await share_of("other") == 1
    async with SessionLocal() as s:
        await cs.delete_connector(s, second.id)
    assert await share_of("other") == 0


async def test_sync_share_tools_repairs_a_hand_written_row() -> None:
    await add_agent("stray", share_tools=True)
    assert await share_of("stray") == 1
    async with SessionLocal() as s:
        await cs.sync_share_tools(s)
        await s.commit()
    assert await share_of("stray") == 0


async def test_agent_tools_refuses_a_never_connector_when_enabled() -> None:
    await add_agent("dbmon", HANA, expose_chat=False)
    with pytest.raises(ConnectorConfigError) as info:
        await create(tools("db", "dbmon"))
    assert str(info.value) == (
        "config.agent: an agent offered as a connector may not hold a builtin:hana entry")
    # Stored switched off (a later migration lists it), and refused on enabling.
    row = await create(tools("db", "dbmon", enabled=False))
    assert await share_of("dbmon") == 0
    async with SessionLocal() as s:
        with pytest.raises(ConnectorConfigError):
            await cs.update_connector(s, row.id, edit(row, enabled=True), principal=ADMIN)


async def test_agent_tools_of_an_advanced_agent_is_for_advanced_users_only() -> None:
    await add_agent("dev", tier="advanced")
    with pytest.raises(ConnectorConfigError) as info:
        await create(tools("dev", "dev"))
    assert str(info.value) == (
        "audience: must be advanced: the agent is of tier advanced")
    row = await create(tools("dev", "dev", audience="advanced"))
    assert row.audience == "advanced"


async def test_reach_rule_in_storage_from_an_agent_save() -> None:
    await add_agent("helper")
    await create(tools("notes", "helper"))
    with pytest.raises(ValueError) as info:
        await add_agent("helper", [*NOTES, {"url": "builtin:ariba", "auth_mode": "destination",
                                            "oauth": {"destination": "ARIBA"}}])
    assert str(info.value) == (
        'mcp_servers: this agent\'s tools are offered as connector "notes": an agent '
        "offered as a connector may not hold a builtin:ariba entry")
    with pytest.raises(ValueError) as info:
        await add_agent("helper", tier="advanced")
    assert str(info.value) == (
        'tier: this agent\'s tools are offered as connector "notes" to everyone; set '
        "the connector's audience to advanced first")
    # A disabled entry does not hold the agent back.
    await add_agent("free")
    row = await create(tools("free", "free", enabled=False))
    await add_agent("free", [*NOTES, {"url": "builtin:reconcile", "auth_mode": "none"}])
    assert row.enabled == 0


async def test_reach_rule_through_a_rename() -> None:
    await add_agent("helper")
    await create(tools("notes", "helper"))
    async with SessionLocal() as s:
        with pytest.raises(ValueError, match="offered as connector"):
            await cs.check_connector_reach(
                s, name="helper2", stored_name="helper", tier="basic",
                servers=[{"url": "builtin:reconcile", "auth_mode": "none"}])
        await cs.check_connector_reach(s, name="helper2", stored_name="helper", tier="basic",
                                       servers=NOTES)


async def test_reach_rule_in_the_admin_update_route() -> None:
    from httpx import ASGITransport, AsyncClient

    import app as app_module

    await add_agent("helper")
    await create(tools("notes", "helper"))
    async with SessionLocal() as s:
        agent = (await s.execute(select(AgentConfig).where(AgentConfig.name == "helper"))
                 ).scalar_one()
    body = {"name": "helper", "description": "d", "instructions": "i",
            "mcp_servers": [*NOTES, {"url": "builtin:reconcile", "auth_mode": "none"}]}
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as client:
        response = await client.put(f"/admin/api/agents/{agent.id}", json=body)
    assert response.status_code == 422
    assert response.json()["detail"] == (
        'mcp_servers: this agent\'s tools are offered as connector "notes": an agent '
        "offered as a connector may not hold a builtin:reconcile entry")
