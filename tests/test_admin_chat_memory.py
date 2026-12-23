"""The "Agent memory" switch of an admin agent (``chat_memory``) through the
admin API, the imports and the seed (design 2026-12-22).

Unlike ``channel_safe`` it is ON for a new agent: a writer that does not
carry the key keeps what is stored (a new row: on), an explicit ``false``
switches off. The HTTP import, the seed and ``scripts/import_bundle.py``
store it on only for the JSON boolean ``true`` once the key is there (the
script refuses any other value).

Run:  .venv/bin/python -m pytest tests/test_admin_chat_memory.py -q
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
from agents.db import SessionLocal, get_agent_by_name, init_db  # noqa: E402

PREFIX = "cmem-adm-"
SERVERS = [{"url": "https://cmem-adm.example.com/mcp", "auth_mode": "none"}]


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


async def test_create_stores_it_and_list_and_detail_answer_it(client):
    r = await client.post("/admin/api/agents", json=agent("on", chat_memory=True))
    assert r.status_code == 201, r.text
    assert r.json()["chat_memory"] is True
    assert (await _row("on")).chat_memory == 1
    got = await client.get(f"/admin/api/agents/{r.json()['id']}")
    assert got.status_code == 200 and got.json()["chat_memory"] is True
    listed = {a["name"]: a for a in (await client.get("/admin/api/agents")).json()}
    assert listed[PREFIX + "on"]["chat_memory"] is True


async def test_create_without_the_key_is_on(client):
    r = await client.post("/admin/api/agents", json=agent("plain"))
    assert r.status_code == 201, r.text
    assert r.json()["chat_memory"] is True and (await _row("plain")).chat_memory == 1
    r = await client.post("/admin/api/agents", json=agent("off", chat_memory=False))
    assert r.json()["chat_memory"] is False and (await _row("off")).chat_memory == 0


async def test_update_keeps_when_absent_and_switches_off_on_false(client):
    r = await client.post("/admin/api/agents", json=agent("upd", chat_memory=True))
    agent_id = r.json()["id"]
    r = await client.put(f"/admin/api/agents/{agent_id}", json=agent("upd", description="e"))
    assert r.status_code == 200, r.text
    assert r.json()["chat_memory"] is True and (await _row("upd")).chat_memory == 1
    r = await client.put(f"/admin/api/agents/{agent_id}", json=agent("upd", chat_memory=False))
    assert r.status_code == 200 and r.json()["chat_memory"] is False
    assert (await _row("upd")).chat_memory == 0
    r = await client.put(f"/admin/api/agents/{agent_id}", json=agent("upd", chat_memory=True))
    assert r.status_code == 200 and r.json()["chat_memory"] is True


async def test_a_value_that_is_no_boolean_is_a_422_at_the_field(client):
    r = await client.post("/admin/api/agents", json=agent("bad", chat_memory="maybe"))
    assert r.status_code == 422
    assert any(d["loc"][-1] == "chat_memory" for d in r.json()["detail"])
    assert "maybe" not in r.text


async def test_export_carries_it_and_import_is_strict(client):
    r = await client.post("/admin/api/agents", json=agent("exp", chat_memory=True))
    assert r.status_code == 201, r.text
    exported = next(a for a in (await client.get("/admin/api/export")).json()["agents"]
                    if a["name"] == PREFIX + "exp")
    assert exported["chat_memory"] is True
    await client.delete(f"/admin/api/agents/{r.json()['id']}?force=true")
    r = await client.post("/admin/api/import", json={"agents": [exported]})
    assert r.status_code == 200, r.text
    assert (await _row("exp")).chat_memory == 1
    legacy = {k: v for k, v in exported.items() if k != "chat_memory"}
    r = await client.post("/admin/api/import", json={"agents": [legacy]})
    assert r.status_code == 200 and (await _row("exp")).chat_memory == 1
    r = await client.post("/admin/api/import", json={"agents": [
        {**exported, "chat_memory": "true"}]})
    assert r.status_code == 200, r.text
    assert (await _row("exp")).chat_memory == 0


async def test_seed_stores_it_only_for_the_json_boolean_true(client, tmp_path, monkeypatch):
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"agents": [
        agent("seed-on", chat_memory=True),
        agent("seed-str", chat_memory="true"),
        agent("seed-none"),
    ]}))

    async def _no_agents(session):
        return []

    monkeypatch.setattr(admin_module, "list_agents", _no_agents)
    await admin_module.seed_from_file_if_empty(seed)
    assert (await _row("seed-on")).chat_memory == 1
    assert (await _row("seed-str")).chat_memory == 0
    assert (await _row("seed-none")).chat_memory == 1


def _script():
    spec = importlib.util.spec_from_file_location(
        "import_bundle_script_chat_memory", ROOT / "scripts" / "import_bundle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_import_script_applies_keeps_and_switches_off(client, capsys):
    script = _script()
    assert await script.import_bundle({"agents": [agent("scr", chat_memory=True)]}) == []
    assert (await _row("scr")).chat_memory == 1
    assert await script.import_bundle({"agents": [agent("scr", description="e")]}) == []
    assert (await _row("scr")).chat_memory == 1
    assert await script.import_bundle({"agents": [agent("scr", chat_memory=False)]}) == []
    assert (await _row("scr")).chat_memory == 0


@pytest.mark.parametrize("value", ["true", 1, None])
async def test_the_import_script_refuses_a_non_boolean_switch(client, capsys, value):
    script = _script()
    failed = await script.import_bundle({"agents": [agent("scr-str", chat_memory=value)]})
    out = capsys.readouterr().out
    assert failed == [PREFIX + "scr-str"]
    assert script.CHAT_MEMORY_NOT_BOOLEAN == (
        "chat_memory: must be a JSON boolean (true or false)")
    assert f"FAIL   agent {PREFIX}scr-str: {script.CHAT_MEMORY_NOT_BOOLEAN}" in out
    assert await _row("scr-str") is None
