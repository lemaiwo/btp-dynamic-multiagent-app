"""Connector library, review of task 1: what a stored secret belongs to.

- A change of the sign-in settings (``mcp``: URL, auth mode, the OAuth
  client and its endpoints, the destination; Microsoft: tenant and client
  id; Google: the client id) needs a new secret in the same write: an admin
  who cannot read the stored secret must not be able to send it elsewhere.
- The tokens of the old sign-in go when nothing signs in with them any more.
- A database error on a statement that binds the secret leaves with a fixed
  text and no cause (its text would carry the bound values).

Run:  .venv/Scripts/python -m pytest tests/test_connectors_store_signin.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import Update, delete, select  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402

import app as app_module  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.connectors.config import ConnectorConfigError  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatUserConnector,
    Connector,
    McpOAuthToken,
    SessionLocal,
    init_db,
)

TENANT = "00000000-0000-0000-0000-000000000000"
OTHER_TENANT = "00000000-0000-0000-0000-000000000001"
CLIENT = "11111111-2222-3333-4444-555555555555"
OTHER_CLIENT = "11111111-2222-3333-4444-555555555556"
SECRET = "Zq7StoredSecret~value"
NEW_SECRET = "Zq7NewSecret~value"
BOB = "bob@example.com"
ALICE = "alice@example.com"
MANUAL = {"authorize_url": "https://login.example.com/a",
          "token_url": "https://login.example.com/t", "client_id": "app"}


def entry(slug: str, type_: str, config: dict[str, Any]) -> dict[str, Any]:
    return {"slug": slug, "type": type_, "name": "Entry", "description": "", "enabled": True,
            "audience": "everyone", "config": config, "secret": {"client_secret": SECRET}}


def outlook(**config: Any) -> dict[str, Any]:
    return {"tenant": TENANT, "client_id": CLIENT, "allow_send": True, **config}


def calendar(**config: Any) -> dict[str, Any]:
    return {"tenant": TENANT, "client_id": CLIENT, **config}


def mcp(url: str = "https://mcp.example.com/mcp", **oauth: Any) -> dict[str, Any]:
    return {"url": url, "auth_mode": "oauth2", "oauth": {**MANUAL, **oauth}}


def edit(row: Connector, **changes: Any) -> dict[str, Any]:
    data = {"name": row.name, "description": row.description, "enabled": bool(row.enabled),
            "audience": row.audience, "config": json.loads(row.config_json)}
    data.update(changes)
    return data


@pytest.fixture(autouse=True)
async def clean_db(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("MCP_URL_ALLOWLIST", ".example.com")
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


async def create(data: dict[str, Any]) -> Connector:
    async with SessionLocal() as s:
        return await cs.create_connector(s, data, principal=BOB)


async def stored_secret(connector_id: str) -> Any:
    async with SessionLocal() as s:
        return await cs.secret_of(s, connector_id)


# One case per field the secret belongs to, for every type that has a secret.
CHANGES = [
    ("outlook_mail", outlook(), outlook(tenant=OTHER_TENANT)),
    ("outlook_mail", outlook(), outlook(client_id=OTHER_CLIENT)),
    ("outlook_calendar", calendar(), calendar(tenant="contoso.example.com")),
    ("outlook_calendar", calendar(), calendar(client_id=OTHER_CLIENT)),
    ("gmail", {"client_id": "app.apps.example"}, {"client_id": "other.apps.example"}),
    ("mcp", mcp(), mcp(url="https://elsewhere.example.com/mcp")),
    ("mcp", mcp(), mcp(token_url="https://attacker.example.com/t")),
    ("mcp", mcp(), mcp(authorize_url="https://attacker.example.com/a")),
    ("mcp", mcp(), mcp(client_id="other-app")),
    ("teams", calendar(), calendar(tenant=OTHER_TENANT)),
    ("teams", calendar(), calendar(client_id=OTHER_CLIENT)),
    ("sharepoint", calendar(), calendar(tenant="contoso.example.com")),
    ("sharepoint", calendar(), calendar(client_id=OTHER_CLIENT)),
]


@pytest.mark.parametrize("type_, before, after", CHANGES)
async def test_a_new_sign_in_needs_a_new_secret(type_: str, before: dict, after: dict) -> None:
    row = await create(entry("e1", type_, before))
    async with SessionLocal() as s:
        with pytest.raises(ConnectorConfigError) as info:
            await cs.update_connector(s, row.id, edit(row, config=after), principal=BOB)
    assert str(info.value) == "secret: required when the sign-in settings change"
    assert SECRET not in str(info.value)
    async with SessionLocal() as s:
        kept = await cs.get_connector(s, row.id)
        assert json.loads(kept.config_json) == json.loads(row.config_json)
    assert await stored_secret(row.id) == {"client_secret": SECRET}
    # With the new secret in the same write the change goes through.
    async with SessionLocal() as s:
        changed = await cs.update_connector(
            s, row.id, {**edit(row, config=after), "secret": {"client_secret": NEW_SECRET}},
            principal=BOB)
    assert changed is not None and changed.has_secret == 1
    assert await stored_secret(row.id) == {"client_secret": NEW_SECRET}


@pytest.mark.parametrize("type_, before, after", [
    ("outlook_mail", outlook(), outlook(allow_send=False)),
    ("outlook_mail", outlook(), outlook(recipient_domains=["example.com"])),
    ("outlook_calendar", calendar(), calendar(max_window_days=7)),
    ("gmail", {"client_id": "app.apps.example"},
     {"client_id": "app.apps.example", "allow_send": True}),
    ("mcp", mcp(), mcp(scope="openid")),
    ("mcp", mcp(), {**mcp(), "direct_tools": ["SAPRead"]}),
    ("teams", calendar(), calendar(allow_channel_read=False, allow_channel_post=True,
                                   teams=["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"])),
    ("sharepoint", calendar(), calendar(allow_upload=True,
                                        sites=["https://contoso.sharepoint.com/sites/a"])),
])
async def test_other_changes_keep_the_secret(type_: str, before: dict, after: dict) -> None:
    row = await create(entry("e1", type_, before))
    async with SessionLocal() as s:
        changed = await cs.update_connector(s, row.id, edit(row, config=after, name="New"),
                                            principal=BOB)
    assert changed.name == "New" and changed.has_secret == 1
    assert await stored_secret(row.id) == {"client_secret": SECRET}


async def test_an_entry_without_a_stored_secret_may_change_its_sign_in() -> None:
    data = {**entry("e1", "outlook_mail", outlook()), "enabled": False}
    del data["secret"]
    row = await create(data)
    async with SessionLocal() as s:
        changed = await cs.update_connector(
            s, row.id, edit(row, config=outlook(tenant=OTHER_TENANT)), principal=BOB)
    assert json.loads(changed.config_json)["tenant"] == OTHER_TENANT


async def _tokens(key: str) -> int:
    async with SessionLocal() as s:
        rows = await s.execute(select(McpOAuthToken).where(McpOAuthToken.server_key == key))
        return len(rows.scalars().all())


async def _add_token(user: str, key: str) -> None:
    async with SessionLocal() as s:
        s.add(McpOAuthToken(user_id=user, server_key=key, access_token="tok"))
        await s.commit()


async def test_the_old_sign_in_tokens_go_when_nothing_uses_them() -> None:
    row = await create(entry("e1", "outlook_mail", outlook()))
    old_key = cs.sign_in_key_of(row)
    for user in (ALICE, BOB):
        await _add_token(user, old_key)
    async with SessionLocal() as s:
        changed = await cs.update_connector(
            s, row.id, {**edit(row, config=outlook(tenant=OTHER_TENANT)),
                        "secret": {"client_secret": NEW_SECRET}}, principal=BOB)
    assert cs.sign_in_key_of(changed) != old_key
    assert await _tokens(old_key) == 0


async def test_the_old_sign_in_tokens_stay_while_another_entry_uses_them() -> None:
    first = await create(entry("e1", "outlook_mail", outlook()))
    await create(entry("e2", "outlook_calendar", calendar()))
    old_key = cs.sign_in_key_of(first)
    await _add_token(ALICE, old_key)
    async with SessionLocal() as s:
        await cs.update_connector(
            s, first.id, {**edit(first, config=outlook(client_id=OTHER_CLIENT)),
                          "secret": {"client_secret": NEW_SECRET}}, principal=BOB)
    assert await _tokens(old_key) == 1


async def test_an_unchanged_sign_in_keeps_its_tokens() -> None:
    row = await create(entry("e1", "mcp", mcp()))
    key = cs.sign_in_key_of(row)
    await _add_token(ALICE, key)
    async with SessionLocal() as s:
        await cs.update_connector(s, row.id, edit(row, name="Renamed"), principal=BOB)
    assert await _tokens(key) == 1


async def test_a_database_error_on_the_secret_update_names_no_value(monkeypatch) -> None:
    row = await create(entry("e1", "outlook_mail", outlook()))
    async with SessionLocal() as s:
        real_execute = s.execute

        async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(statement, Update) and "secret_json" in str(statement):
                raise OperationalError("UPDATE connectors SET secret_json=?",
                                       {"secret_json": NEW_SECRET}, Exception(NEW_SECRET))
            return await real_execute(statement, *args, **kwargs)

        monkeypatch.setattr(s, "execute", execute)
        with pytest.raises(cs.ConnectorStoreError) as info:
            await cs.update_connector(
                s, row.id, {**edit(row), "secret": {"client_secret": NEW_SECRET}},
                principal=BOB)
    assert str(info.value) == "the secret could not be stored"
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert await stored_secret(row.id) == {"client_secret": SECRET}


async def test_a_database_error_on_the_insert_names_no_value(monkeypatch) -> None:
    async with SessionLocal() as s:
        async def flush(*args: Any, **kwargs: Any) -> None:
            raise OperationalError("INSERT INTO connectors", {"secret_json": SECRET},
                                   Exception(SECRET))

        monkeypatch.setattr(s, "flush", flush)
        with pytest.raises(cs.ConnectorStoreError) as info:
            await cs.create_connector(s, entry("e1", "outlook_mail", outlook()), principal=BOB)
    assert str(info.value) == "the secret could not be stored"
    assert info.value.__cause__ is None and info.value.__suppress_context__


async def test_the_admin_routes_answer_a_store_error_with_a_fixed_503(monkeypatch) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise cs.ConnectorStoreError(cs.SECRET_NOT_STORED)

    monkeypatch.setattr(cs, "create_connector", broken)
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as client:
        r = await client.post("/admin/api/connectors",
                              json=entry("e1", "outlook_mail", outlook()))
    assert (r.status_code, r.json()["detail"]) == (503, "the secret could not be stored")
    assert SECRET not in r.text


async def test_the_admin_route_refuses_a_new_sign_in_without_a_secret() -> None:
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as client:
        created = (await client.post("/admin/api/connectors",
                                     json=entry("e1", "mcp", mcp()))).json()
        body = {key: created[key] for key in ("name", "description", "enabled", "audience")}
        r = await client.put(f"/admin/api/connectors/{created['id']}", json={
            **body, "config": mcp(token_url="https://attacker.example.com/t"),
            "expected_updated_at": created["updated_at"]})
    assert (r.status_code, r.json()["detail"]) == (
        422, "secret: required when the sign-in settings change")
