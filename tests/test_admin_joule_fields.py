"""The SAP Joule switch of an agent through the admin API and the imports.

``expose_joule`` follows ``expose_invoke``: a writer that does not carry the
key (an older client or bundle) keeps what is stored, an explicit ``false``
switches off, the switch needs an ``api_slug``. The HTTP import, the seed and
``scripts/import_bundle.py`` store it on only for the JSON boolean ``true``
(the script refuses any other value). The update route writes the row itself,
so it checks the reach rules on the switch as the row will hold it.

Run:  .venv/bin/python -m pytest tests/test_admin_joule_fields.py -q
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
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ["MCP_URL_ALLOWLIST"] = ""

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

import app as app_module  # noqa: E402
from agents import admin as admin_module  # noqa: E402
from agents.db import (  # noqa: E402
    BITBUCKET_APPROVER_JOULE_MESSAGE,
    HANA_JOULE_MESSAGE,
    SessionLocal,
    get_agent_by_name,
    init_db,
)

PREFIX = "jou-adm-"
SERVERS = [{"url": "https://jou-adm.example.com/mcp", "auth_mode": "none"}]
# Values that must never come back in a refusal.
BB_DEST = "BB_SECRET_DEST_J8"
HANA_DEST = "HANA_SECRET_DEST_J8"
APPROVING = [{"url": "builtin:bitbucket", "auth_mode": "destination", "oauth": {
    "destination": BB_DEST, "workspace": "acme-ws",
    "allow_comment": True, "allow_approve": True}}]
HANA = [{"url": "builtin:hana", "auth_mode": "destination",
         "oauth": {"systems": [{"name": "jsys", "destination": HANA_DEST}]}}]


def agent(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": PREFIX + name, "description": "d", "instructions": "i",
            "mcp_servers": SERVERS, **extra}


@pytest.fixture
async def client():
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c
        for a in (await c.get("/admin/api/agents")).json():
            if a["name"].startswith(PREFIX):
                await c.delete(f"/admin/api/agents/{a['id']}?force=true")


async def _row(name: str):
    async with SessionLocal() as session:
        return await get_agent_by_name(session, PREFIX + name)


def _no_values(text: str) -> None:
    assert BB_DEST not in text and HANA_DEST not in text


# --- create / update ---------------------------------------------------------

async def test_create_stores_it_and_get_answers_it(client):
    r = await client.post("/admin/api/agents", json=agent(
        "on", api_slug="jou-adm-on", expose_joule=True))
    assert r.status_code == 201, r.text
    assert r.json()["expose_joule"] is True
    assert (await _row("on")).expose_joule == 1
    got = await client.get(f"/admin/api/agents/{r.json()['id']}")
    assert got.status_code == 200 and got.json()["expose_joule"] is True
    listed = {a["name"]: a for a in (await client.get("/admin/api/agents")).json()}
    assert listed[PREFIX + "on"]["expose_joule"] is True


async def test_create_without_the_key_is_off(client):
    r = await client.post("/admin/api/agents", json=agent("plain"))
    assert r.status_code == 201, r.text
    assert r.json()["expose_joule"] is False
    assert (await _row("plain")).expose_joule == 0


async def test_update_keeps_when_absent_and_switches_off_on_false(client):
    r = await client.post("/admin/api/agents", json=agent(
        "upd", api_slug="jou-adm-upd", expose_joule=True))
    assert r.status_code == 201, r.text
    agent_id = r.json()["id"]
    r = await client.put(f"/admin/api/agents/{agent_id}",
                         json=agent("upd", api_slug="jou-adm-upd", description="e"))
    assert r.status_code == 200, r.text
    assert r.json()["expose_joule"] is True
    assert (await _row("upd")).expose_joule == 1
    r = await client.put(f"/admin/api/agents/{agent_id}", json=agent(
        "upd", api_slug="jou-adm-upd", expose_joule=False))
    assert r.status_code == 200, r.text
    assert r.json()["expose_joule"] is False
    assert (await _row("upd")).expose_joule == 0
    r = await client.put(f"/admin/api/agents/{agent_id}", json=agent(
        "upd", api_slug="jou-adm-upd", expose_joule=True))
    assert r.status_code == 200 and r.json()["expose_joule"] is True


async def test_expose_joule_needs_a_slug(client):
    r = await client.post("/admin/api/agents", json=agent("noslug", expose_joule=True))
    assert r.status_code in (400, 422), r.text
    assert "expose_joule requires an api_slug" in r.text
    assert await _row("noslug") is None
    # On update: the switch sent without a slug.
    r = await client.post("/admin/api/agents", json=agent("later"))
    agent_id = r.json()["id"]
    r = await client.put(f"/admin/api/agents/{agent_id}",
                         json=agent("later", expose_joule=True))
    assert r.status_code in (400, 422), r.text
    assert "expose_joule requires an api_slug" in r.text
    assert (await _row("later")).expose_joule == 0
    # And the slug cleared while the stored switch stays on (key absent).
    r = await client.post("/admin/api/agents", json=agent(
        "slugged", api_slug="jou-adm-slugged", expose_joule=True))
    agent_id = r.json()["id"]
    r = await client.put(f"/admin/api/agents/{agent_id}",
                         json=agent("slugged", api_slug=""))
    assert r.status_code in (400, 422), r.text
    assert "expose_joule requires an api_slug" in r.text
    assert (await _row("slugged")).api_slug == "jou-adm-slugged"


@pytest.mark.parametrize("servers, message", [
    (APPROVING, BITBUCKET_APPROVER_JOULE_MESSAGE),
    (HANA, HANA_JOULE_MESSAGE),
])
async def test_update_refuses_an_approving_or_hana_agent_with_the_switch(
        client, servers, message):
    r = await client.post("/admin/api/agents", json=agent("reach", api_slug="jou-adm-reach"))
    agent_id = r.json()["id"]
    r = await client.put(f"/admin/api/agents/{agent_id}", json=agent(
        "reach", api_slug="jou-adm-reach", mcp_servers=servers, expose_chat=False,
        tier="advanced", expose_joule=True))
    assert r.status_code == 422, r.text
    assert "expose_joule" in r.text
    _no_values(r.text)
    assert (await _row("reach")).expose_joule == 0


@pytest.mark.parametrize("servers, message", [
    (APPROVING, BITBUCKET_APPROVER_JOULE_MESSAGE),
    (HANA, HANA_JOULE_MESSAGE),
])
async def test_update_without_the_key_refuses_the_entry_when_stored_on(
        client, servers, message):
    r = await client.post("/admin/api/agents", json=agent(
        "keep-on", api_slug="jou-adm-keep-on", expose_joule=True))
    assert r.status_code == 201, r.text
    agent_id = r.json()["id"]
    before = await _row("keep-on")
    body = agent("keep-on", api_slug="jou-adm-keep-on", mcp_servers=servers,
                 expose_chat=False, tier="advanced")
    assert "expose_joule" not in body
    r = await client.put(f"/admin/api/agents/{agent_id}", json=body)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == message
    _no_values(r.text)
    after = await _row("keep-on")
    assert after.expose_joule == 1
    assert after.mcp_servers == before.mcp_servers


# --- export / import -----------------------------------------------------------

async def test_export_carries_it_and_import_is_strict(client):
    r = await client.post("/admin/api/agents", json=agent(
        "exp", api_slug="jou-adm-exp", expose_joule=True))
    assert r.status_code == 201, r.text
    exported = next(a for a in (await client.get("/admin/api/export")).json()["agents"]
                    if a["name"] == PREFIX + "exp")
    assert exported["expose_joule"] is True
    await client.delete(f"/admin/api/agents/{r.json()['id']}?force=true")

    r = await client.post("/admin/api/import", json={"agents": [exported]})
    assert r.status_code == 200, r.text
    assert (await _row("exp")).expose_joule == 1
    # A bundle without the key keeps what is stored.
    legacy = {k: v for k, v in exported.items() if k != "expose_joule"}
    legacy["description"] = "legacy"
    r = await client.post("/admin/api/import", json={"agents": [legacy]})
    assert r.status_code == 200, r.text
    row = await _row("exp")
    assert row.description == "legacy" and row.expose_joule == 1
    # Only the JSON boolean true switches it on: the string "true" stores off.
    r = await client.post("/admin/api/import", json={"agents": [
        {**exported, "expose_joule": "true"}]})
    assert r.status_code == 200, r.text
    assert (await _row("exp")).expose_joule == 0


async def test_import_refuses_it_without_slug_or_on_an_approver(client):
    r = await client.post("/admin/api/import", json={"agents": [
        agent("imp-noslug", expose_joule=True)]})
    assert r.status_code == 422, r.text
    assert "expose_joule" in r.text
    r = await client.post("/admin/api/import", json={"agents": [
        agent("imp-bb", mcp_servers=APPROVING, expose_chat=False,
              api_slug="jou-adm-imp-bb", expose_joule=True)]})
    assert r.status_code == 422, r.text
    assert "expose_joule" in r.text
    _no_values(r.text)
    assert await _row("imp-noslug") is None and await _row("imp-bb") is None


# --- seed ----------------------------------------------------------------------

async def test_seed_stores_it_only_for_the_json_boolean_true(client, tmp_path, monkeypatch):
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"agents": [
        agent("seed-on", api_slug="jou-adm-seed-on", expose_joule=True),
        agent("seed-str", api_slug="jou-adm-seed-str", expose_joule="true"),
        agent("seed-none", api_slug="jou-adm-seed-none"),
    ]}))

    # The seed only runs on an empty agent table; this database is shared.
    async def _no_agents(session):
        return []

    monkeypatch.setattr(admin_module, "list_agents", _no_agents)
    await admin_module.seed_from_file_if_empty(seed)
    assert (await _row("seed-on")).expose_joule == 1
    assert (await _row("seed-str")).expose_joule == 0
    assert (await _row("seed-none")).expose_joule == 0


# --- scripts/import_bundle.py -------------------------------------------------

def _script():
    spec = importlib.util.spec_from_file_location(
        "import_bundle_script_joule", ROOT / "scripts" / "import_bundle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_import_script_applies_keeps_and_switches_off(client, capsys):
    script = _script()
    failed = await script.import_bundle({"agents": [
        agent("scr", api_slug="jou-adm-scr", expose_joule=True)]})
    assert failed == [] and (await _row("scr")).expose_joule == 1
    failed = await script.import_bundle({"agents": [
        agent("scr", api_slug="jou-adm-scr", description="e")]})
    assert failed == [] and (await _row("scr")).expose_joule == 1
    failed = await script.import_bundle({"agents": [
        agent("scr", api_slug="jou-adm-scr", expose_joule=False)]})
    assert failed == [] and (await _row("scr")).expose_joule == 0


@pytest.mark.parametrize("value", ["true", "false", 1, None])
async def test_the_import_script_refuses_a_non_boolean_switch(client, capsys, value):
    script = _script()
    failed = await script.import_bundle({"agents": [
        agent("scr-str", api_slug="jou-adm-scr-str", expose_joule=value)]})
    out = capsys.readouterr().out
    assert failed == [PREFIX + "scr-str"]
    assert script.EXPOSE_JOULE_NOT_BOOLEAN == (
        "expose_joule: must be a JSON boolean (true or false)")
    assert (f"FAIL   agent {PREFIX}scr-str: {script.EXPOSE_JOULE_NOT_BOOLEAN}") in out
    assert await _row("scr-str") is None
