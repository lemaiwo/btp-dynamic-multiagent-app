"""Connector library, task 2: the ``connectors`` section of a configuration
bundle (``agents/connectors/bundle.py``) and an old bundle's ``share_tools``.

Export carries every entry by slug with ``has_secret`` and never the secret.
Import is by slug, in the import's one transaction (a refusal anywhere writes
nothing), an entry that needs a secret and has none is stored switched off
with a warning, an unchanged entry is not restamped, ``replace`` removes what
the bundle does not carry. An old bundle's agent with ``share_tools: true``
and no entry naming it gets one by the migration's rules; the import script
does the same.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_bundle.py -q
"""

from __future__ import annotations

import importlib.util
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
os.environ["MCP_URL_ALLOWLIST"] = ""

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete  # noqa: E402

import app as app_module  # noqa: E402
from agents.connectors import bundle as cb  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatUserConnector,
    Connector,
    SessionLocal,
    get_agent_by_name,
    init_db,
)

TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "11111111-2222-3333-4444-555555555555"
SECRET = "Zq9SecretMarker~value"
NOTES = [{"url": "builtin:sapnotes", "auth_mode": "none"}]
ARIBA = [{"url": "builtin:ariba", "auth_mode": "destination", "oauth": {"destination": "ARIBA"}}]
ARIBA_RULE = "an agent offered as a connector may not hold a builtin:ariba entry"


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


@pytest.fixture
async def client():
    await init_db()

    async def wipe() -> None:
        async with SessionLocal() as s:
            for model in (ChatConfirmation, ChatUserConnector, Connector, AgentConfig):
                await s.execute(delete(model))
            await s.commit()

    await wipe()
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c
    await wipe()


async def entries() -> dict[str, Connector]:
    async with SessionLocal() as s:
        return {row.slug: row for row in await cs.list_connectors(s)}


async def shares(name: str) -> int | None:
    async with SessionLocal() as s:
        row = await get_agent_by_name(s, name)
        return None if row is None else row.share_tools


async def importing(client, bundle: dict[str, Any]) -> Any:
    return await client.post("/admin/api/import", json=bundle)


# --- export ----------------------------------------------------------------------------


async def test_export_carries_every_entry_by_slug_and_never_the_secret(client):
    await client.post("/admin/api/agents", json=agent_body("Lender"))
    assert (await client.post("/admin/api/connectors", json=mail())).status_code == 201
    assert (await client.post("/admin/api/connectors",
                              json=offer("lender", "Lender"))).status_code == 201
    r = await client.get("/admin/api/export")
    assert r.status_code == 200 and SECRET not in r.text and "client_secret" not in r.text
    exported = {c["slug"]: c for c in r.json()["connectors"]}
    assert exported["work_mail"] == {
        "slug": "work_mail", "type": "outlook_mail", "name": "Work mail", "description": "",
        "enabled": True, "audience": "everyone",
        "config": {"tenant": TENANT, "client_id": CLIENT, "allow_send": False},
        "has_secret": True}
    assert exported["lender"]["config"] == {"agent": "Lender"}
    agent = next(a for a in r.json()["agents"] if a["name"] == "Lender")
    assert agent["share_tools"] is True


# --- import ----------------------------------------------------------------------------


async def test_a_bundle_moved_to_another_landscape_stores_secretless_entries_off(client):
    await client.post("/admin/api/agents", json=agent_body("Lender"))
    await client.post("/admin/api/connectors", json=mail())
    await client.post("/admin/api/connectors", json=offer("lender", "Lender"))
    exported = (await client.get("/admin/api/export")).json()
    async with SessionLocal() as s:
        await s.execute(delete(Connector))
        await s.execute(delete(AgentConfig))
        await s.commit()
    r = await importing(client, {"agents": exported["agents"],
                                 "connectors": exported["connectors"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["imported_connectors"], body["created_connectors"],
            body["updated_connectors"]) == (2, 2, 0)
    assert ("Connector 'work_mail': stored switched off: it needs a client secret, which a "
            "bundle does not carry; enter it in the admin UI") in body["warnings"]
    rows = await entries()
    assert rows["work_mail"].enabled == 0 and not rows["work_mail"].has_secret
    assert rows["lender"].enabled == 1 and await shares("Lender") == 1
    assert body["offered_connectors"] == []


async def test_the_same_landscape_keeps_its_secret_and_an_unchanged_entry_its_stamp(client):
    await client.post("/admin/api/connectors", json=mail())
    exported = (await client.get("/admin/api/export")).json()["connectors"]
    before = (await entries())["work_mail"].updated_at
    r = await importing(client, {"connectors": exported})
    assert r.status_code == 200, r.text
    assert (r.json()["created_connectors"], r.json()["updated_connectors"]) == (0, 0)
    after = (await entries())["work_mail"]
    assert after.updated_at == before and after.enabled == 1
    changed = [{**exported[0], "name": "Renamed mail"}]
    r = await importing(client, {"connectors": changed})
    assert r.status_code == 200 and r.json()["updated_connectors"] == 1
    row = (await entries())["work_mail"]
    assert row.name == "Renamed mail" and row.enabled == 1 and row.has_secret
    async with SessionLocal() as s:
        assert await cs.secret_of(s, row.id) == {"client_secret": SECRET}


async def test_a_refused_entry_writes_nothing_of_the_bundle(client):
    bad = mail("bad_one", audience="nobody")
    r = await importing(client, {"agents": [agent_body("Fresh")],
                                 "connectors": [mail("fine"), bad, ["not", "an", "object"]]})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "Connector 'bad_one': audience: must be everyone or advanced" in detail
    assert "Connector #3: body: must be an object" in detail
    assert SECRET not in detail
    assert await entries() == {} and await shares("Fresh") is None


async def test_a_secret_the_store_cannot_write_is_an_import_error_and_writes_nothing(
        client, monkeypatch):
    await client.post("/admin/api/connectors", json=mail())

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise cs.ConnectorStoreError(cs.SECRET_NOT_STORED)

    monkeypatch.setattr(cs, "_write_secret", refuse)
    monkeypatch.setattr(cs, "create_connector", refuse)
    changed = {**mail(), "name": "Renamed mail", "secret": {"client_secret": "Other~value9"}}
    r = await importing(client, {"agents": [agent_body("Fresh")],
                                 "connectors": [changed, mail("new_one")]})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "Connector 'work_mail': the secret could not be stored" in detail
    assert "Connector 'new_one': the secret could not be stored" in detail
    assert SECRET not in detail and "Other~value9" not in detail
    rows = await entries()
    assert set(rows) == {"work_mail"} and rows["work_mail"].name == "Work mail"
    assert await shares("Fresh") is None


async def test_the_section_rules(client):
    await client.post("/admin/api/connectors", json=mail())
    r = await importing(client, {"connectors": [
        {**mail(), "type": "gmail", "config": {"client_id": "abc"}}]})
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "Connector 'work_mail': The slug and type of a connector cannot change")
    r = await importing(client, {"connectors": [mail("twice"), mail("twice")]})
    assert r.status_code == 422 and "Connector 'twice': listed more than once" in (
        r.json()["detail"])
    r = await importing(client, {"connectors": [mail(f"c{i}") for i in range(101)]})
    assert r.status_code == 422 and r.json()["detail"] == (
        "connectors: more than 100 connectors in one bundle")
    r = await importing(client, {"connectors": {"slug": "x"}})
    assert r.status_code == 422 and r.json()["detail"] == (
        "connectors: expected a list of connectors")
    r = await importing(client, {"connectors": [{**mail("odd"), "extra": 1}]})
    assert r.status_code == 422 and r.json()["detail"] == (
        "Connector 'odd': body: holds a key a connector does not have")


async def test_replace_removes_what_the_bundle_does_not_carry(client):
    await client.post("/admin/api/connectors", json=mail())
    await client.post("/admin/api/connectors", json=mail("other_mail"))
    exported = (await client.get("/admin/api/export")).json()["connectors"]
    keep = [c for c in exported if c["slug"] == "work_mail"]
    r = await importing(client, {"connectors": keep, "replace": True})
    assert r.status_code == 200, r.text
    assert r.json()["removed_connector_slugs"] == ["other_mail"]
    assert "Connector(s) removed by replace: 'other_mail'" in r.json()["warnings"]
    assert sorted(await entries()) == ["work_mail"]
    # A bundle without the section removes none.
    r = await importing(client, {"agents": [], "replace": True})
    assert r.status_code == 200 and sorted(await entries()) == ["work_mail"]


async def test_replace_refuses_to_remove_an_agent_a_kept_entry_names(client):
    await client.post("/admin/api/agents", json=agent_body("Lender"))
    await client.post("/admin/api/agents", json=agent_body("Other"))
    await client.post("/admin/api/connectors", json=offer("lender", "Lender"))
    exported = (await client.get("/admin/api/export")).json()
    others = [a for a in exported["agents"] if a["name"] == "Other"]
    r = await importing(client, {"agents": others, "connectors": exported["connectors"],
                                 "replace": True})
    assert r.status_code == 422
    assert ("Agent 'Lender' is offered as connector(s) \"lender\": delete those connectors "
            "or point them at another agent first.") in r.json()["detail"]
    # Without the entry in the bundle, replace removes the entry and then the agent.
    r = await importing(client, {"agents": others, "connectors": [mail()], "replace": True})
    assert r.status_code == 200, r.text
    assert r.json()["removed_connector_slugs"] == ["lender"] and r.json()["removed"] == 1
    assert sorted(await entries()) == ["work_mail"] and await shares("Lender") is None


async def test_an_old_bundles_share_tools_becomes_an_entry(client):
    r = await importing(client, {"agents": [
        agent_body("Lender", share_tools=True),
        agent_body("Buyer", mcp_servers=ARIBA, share_tools=True),
        agent_body("Stringy", share_tools="true"),
        agent_body("Plain"),
    ]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["offered_connectors"] == ["lender", "buyer"]
    assert "Agent 'Lender': shared its tools; now offered as connector \"lender\"" in (
        body["warnings"])
    assert (f"Agent 'Buyer': shared its tools; offered as connector \"buyer\", switched off: "
            f"{ARIBA_RULE}") in body["warnings"]
    rows = await entries()
    assert sorted(rows) == ["buyer", "lender"]
    assert (rows["lender"].enabled, rows["buyer"].enabled) == (1, 0)
    assert [await shares(n) for n in ("Lender", "Buyer", "Stringy", "Plain")] == [1, 0, 0, 0]
    # Imported again: an entry names them now, nothing more is made.
    r = await importing(client, {"agents": [agent_body("Lender", share_tools=True)]})
    assert r.status_code == 200 and r.json()["offered_connectors"] == []
    assert sorted(await entries()) == ["buyer", "lender"]


async def test_the_import_script_offers_an_old_sharer(client, capsys):
    spec = importlib.util.spec_from_file_location(
        "import_bundle_for_connectors", ROOT / "scripts" / "import_bundle.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    failed = await script.import_bundle({"agents": [agent_body("Scripted", share_tools=True)]})
    assert failed == []
    assert 'connector "scripted"' in capsys.readouterr().out
    assert list(await entries()) == ["scripted"] and await shares("Scripted") == 1
    # `false` is ignored now: the entry decides.
    failed = await script.import_bundle({"agents": [agent_body("Scripted", share_tools=False)]})
    assert failed == [] and await shares("Scripted") == 1


async def test_the_module_reads_without_a_database():
    errors: list[str] = []
    assert cb._section(None, errors) is None and cb._section([], errors) is None
    assert errors == []
    assert json.dumps(cb.MAX_IMPORT_CONNECTORS) == "100"
