"""The document shelf in a real registry build: which rows get one, that the
``builtin:ariba`` and ``builtin:sharepoint`` factories of a row share it, that
two agents never share one, and that a retired build clears it.

Run:  python -m pytest tests/test_document_shelf_registry.py
"""

from __future__ import annotations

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
os.environ.pop("MCP_URL_ALLOWLIST", None)
for _var in ("DESTINATION_CLIENT_ID", "DESTINATION_CLIENT_SECRET",
             "DESTINATION_URI", "DESTINATION_TOKEN_URL", "DESTINATION_UAA_URL"):
    os.environ.pop(_var, None)

import pytest  # noqa: E402

ARIBA = {"url": "builtin:ariba", "auth_mode": "destination",
         "oauth": {"destination": "ARIBA_SOURCING"}}
SP_OAUTH = {"destination": "SP_GRAPH", "site": "tenant.sharepoint.com:/sites/example",
            "library": "Documents", "upload_folder": "Offers"}


def sharepoint(**over: Any) -> dict[str, Any]:
    return {"url": "builtin:sharepoint", "auth_mode": "destination",
            "oauth": {**SP_OAUTH, **over}}


@pytest.fixture
def binding(monkeypatch):
    """A destination service binding by name; nothing is called."""
    monkeypatch.setenv("DESTINATION_CLIENT_ID", "cid")
    monkeypatch.setenv("DESTINATION_CLIENT_SECRET", "placeholder")
    monkeypatch.setenv("DESTINATION_URI", "https://destination.example.com")
    monkeypatch.setenv("DESTINATION_TOKEN_URL", "https://login.example.com/oauth/token")


@pytest.fixture
def seen(monkeypatch):
    """Every builtin toolset the registry builds: (agent, url, shelf in its
    context, the toolset)."""
    from agents import registry as registry_module

    real = registry_module.build_builtin_toolset
    calls: list[tuple[str, str, Any, Any]] = []

    def recording(url, oauth, auth_mode=None, *, context=None):
        toolset = real(url, oauth, auth_mode, context=context)
        calls.append(((context or {}).get("agent_name"), str(url).lower(),
                      (context or {}).get("document_shelf"), toolset))
        return toolset

    monkeypatch.setattr(registry_module, "build_builtin_toolset", recording)
    return calls


async def _build(agents: dict[str, list[dict[str, Any]]]):
    from pydantic_ai.models.test import TestModel
    from sqlalchemy import delete

    from agents import registry as registry_module
    from agents.db import AgentConfig, SessionLocal, SkillConfig, init_db, upsert_agent

    await init_db()
    async with SessionLocal() as s:
        await s.execute(delete(AgentConfig))
        await s.execute(delete(SkillConfig))
        for name, servers in agents.items():
            await upsert_agent(s, name=name, description="d", instructions="i",
                               mcp_servers=servers)
        await s.commit()
    real_get_model = registry_module.get_model
    registry_module.get_model = lambda *a, **k: TestModel()
    try:
        return await registry_module.build_orchestrator()
    finally:
        registry_module.get_model = real_get_model


def _of(seen, agent: str, url: str):
    return [(shelf, toolset) for a, u, shelf, toolset in seen if a == agent and u == url]


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_one_shelf_per_row_with_ariba_and_an_uploading_sharepoint(seen):
    from agents.document_shelf import DocumentShelf

    await _build({
        "buyer": [ARIBA, sharepoint(allow_upload=True)],
        "buyer2": [ARIBA, sharepoint(allow_upload=True)],
    })
    shelves = {}
    for agent in ("buyer", "buyer2"):
        [(a_shelf, a_toolset)] = _of(seen, agent, "builtin:ariba")
        [(s_shelf, s_toolset)] = _of(seen, agent, "builtin:sharepoint")
        assert isinstance(a_shelf, DocumentShelf)
        assert a_shelf is s_shelf
        # The factories keep it: the Ariba client shelves, SharePoint holds it.
        assert a_toolset.document_shelf is a_shelf
        assert a_toolset.ariba_client.shelf is a_shelf
        assert s_toolset.document_shelf is a_shelf
        shelves[agent] = a_shelf
    assert shelves["buyer"] is not shelves["buyer2"]


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_no_shelf_without_both_entries_or_without_allow_upload(seen):
    await _build({
        "ariba_only": [ARIBA],
        "sp_only": [sharepoint(allow_upload=True)],
        "no_upload": [ARIBA, sharepoint()],
    })
    assert [shelf for a, _, shelf, _ in seen] == [None] * len(seen)
    assert {a for a, *_ in seen} == {"ariba_only", "sp_only", "no_upload"}
    for _, _, _, toolset in seen:
        assert toolset.document_shelf is None


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_a_retired_build_clears_its_shelves(seen):
    from agents.document_shelf import ShelvedDocument
    from agents.registry import Registry

    build = await _build({"buyer": [ARIBA, sharepoint(allow_upload=True)]})
    [(shelf, _)] = _of(seen, "buyer", "builtin:ariba")
    shelf.put(ShelvedDocument(event_id="E", supplier="S", document_id="d",
                              data=b"%PDF", media_type="application/pdf",
                              file_name="f.pdf", supplier_name=""))
    registry = Registry()
    registry._retired.append(build)
    await registry._close_idle_retired()
    assert len(shelf) == 0


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_no_upload_document_when_the_ariba_toolset_failed_to_build(seen, monkeypatch):
    """The shelf would only ever answer ``unknown_document``: the SharePoint
    toolset is built without ``upload_document`` (and keeps ``upload_workbook``)."""
    from agents import registry as registry_module

    recording = registry_module.build_builtin_toolset

    def ariba_fails(url, oauth, auth_mode=None, *, context=None):
        if str(url).lower() == "builtin:ariba":
            raise ValueError("ariba misconfigured")
        return recording(url, oauth, auth_mode, context=context)

    monkeypatch.setattr(registry_module, "build_builtin_toolset", ariba_fails)
    await _build({
        "buyer": [sharepoint(allow_upload=True), ARIBA],
        "fine": [ARIBA, sharepoint(allow_upload=True)],
    })
    [(_, broken)] = _of(seen, "buyer", "builtin:sharepoint")
    assert set(broken.tools) == {"upload_workbook"}
    assert broken.document_shelf is None
    [(_, fine)] = _of(seen, "fine", "builtin:sharepoint")
    assert "upload_document" not in fine.tools  # its Ariba failed as well
