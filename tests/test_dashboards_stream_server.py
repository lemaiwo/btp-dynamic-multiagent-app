"""The real-backend e2e server of saved dashboards works without a browser.

``tests/e2e/dashboards_stream_server.py`` starts the real app with a scripted
``FunctionModel`` and two admin agents (``reporter``, which may refresh, and
``writer``, whose Jira entry may comment and so may not). These tests drive the
same wiring through the app's ASGI interface (no browser, no socket) and prove
every path of the script through the real routes: a chat turn makes a
dashboard, Save offers ``reporter`` only, opening a saved dashboard calls no
model, a refresh brings new values and one ledger row, a ``bad`` request ends
``invalid_data`` with the old data kept, a ``slow`` one ends ``timeout``, a
``text`` one ``no_result``, an edit reorders and hides widgets, a stale PATCH
is 409, ``/_e2e`` ages a dashboard so it is stale on open, writes a later
layout version (422 on open), the basic user gets 404 for the developer's
dashboard, a wide chat dashboard is refused at save, and Delete removes the
rows.

They also pin that the server is test-only: nothing the app ships imports it,
and the MTA build leaves ``tests/`` out of the archive.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_dashboards_stream_server.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "e2e"))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import dashboards_stream_server as server  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402
import yaml  # noqa: E402
from pydantic_ai.messages import (  # noqa: E402
    ModelRequest,
    RetryPromptPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo  # noqa: E402
from pydantic_ai.tools import ToolDefinition  # noqa: E402

from agents.db import init_db  # noqa: E402
from agents.json_schema_subset import validate  # noqa: E402
from agents.registry import registry  # noqa: E402
from agents.webchat import dashboard_layout as dl  # noqa: E402
from agents.webchat import dashboard_refresh as refresh  # noqa: E402

pytestmark = pytest.mark.usefixtures("real_agents_and_mcp")

JSON = {"X-Requested-With": "XMLHttpRequest"}
URL = "/chat/api/my/dashboards"
REPORTER, WRITER = "admin:reporter", "admin:writer"


@pytest.fixture
async def world(monkeypatch: Any) -> Any:
    """The server's wiring through monkeypatch, the two agents, and an ASGI
    client on the real app as the server serves it (``E2EApp``)."""
    import app as app_module

    for name, value in server.RUNTIME_ENV.items():
        monkeypatch.setenv(name, value)
    for name in server.RUNTIME_UNSET:
        monkeypatch.delenv(name, raising=False)
    server.install(patch=monkeypatch.setattr)
    server.SCRIPT.reset()
    await init_db()
    await server.wipe()
    await server.add_agents()
    saved = registry._build
    await registry.reload()
    asgi = server.E2EApp(app_module.app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url=server.BASE,
                                 headers=JSON) as client:
        yield types.SimpleNamespace(client=client)
    await refresh.drain(timeout=10)
    registry._build = saved
    await server.wipe()


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for block in body.split("\n\n"):
        name = re.search(r"^event: (.+)$", block, re.MULTILINE)
        data = re.search(r"^data: (.+)$", block, re.MULTILINE)
        if name and data:
            out.append((name.group(1), json.loads(data.group(1))))
    return out


async def _chat_file(client: httpx.AsyncClient, text: str) -> str:
    """A chat turn that asks for a dashboard; answers the file id it made."""
    r = await client.post("/chat/api/conversations", json={"access": "basic"})
    assert r.status_code in (200, 201), r.text
    cid = r.json()["id"]
    r = await client.post(f"/chat/api/conversations/{cid}/messages", files={"text": (None, text)})
    assert r.status_code == 200, r.text
    events = _events(r.text)
    assert events[-1][0] == "done", events[-3:]
    files = [data["file_id"] for name, data in events if name == "file"]
    assert len(files) == 1, events
    return files[0]


async def _saved(client: httpx.AsyncClient, **extra: Any) -> dict[str, Any]:
    file_id = await _chat_file(client, "Make me a dashboard of the open items")
    body = {"file_id": file_id, "agent_ref": REPORTER,
            "refresh_prompt": "Show the open items per team.", **extra}
    r = await client.post(f"{URL}/from-file", json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def _patch(client: httpx.AsyncClient, dashboard: dict[str, Any],
                 **changes: Any) -> httpx.Response:
    return await client.patch(f"{URL}/{dashboard['id']}",
                              json={"expected_updated_at": dashboard["updated_at"], **changes})


async def _refresh(client: httpx.AsyncClient, did: str) -> dict[str, Any]:
    r = await client.post(f"{URL}/{did}/refresh")
    assert r.status_code == 202, r.text
    assert await refresh.drain(timeout=10) == 0
    status = (await client.get(f"{URL}/{did}/status")).json()
    assert status["refreshing"] is False
    return status


async def _e2e(client: httpx.AsyncClient, path: str, method: str = "GET") -> Any:
    r = await client.request(method, f"{server.E2E_PREFIX}{path}")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# The whole run through the real routes
# ---------------------------------------------------------------------------
async def test_chat_dashboard_saves_on_reporter_only(world: Any) -> None:
    client = world.client
    agents = (await client.get(f"{URL}/agents")).json()
    assert [a["ref"] for a in agents] == [REPORTER]
    file_id = await _chat_file(client, "Make me a dashboard of the open items")
    refused = await client.post(f"{URL}/from-file", json={
        "file_id": file_id, "agent_ref": WRITER, "refresh_prompt": "x"})
    assert refused.status_code == 422
    assert refused.json()["detail"] == ("This agent cannot refresh dashboards: "
                                        "it can write, send or approve")
    saved = await _saved(client)
    assert [w["type"] for w in saved["layout"]["widgets"]] == ["table", "bar", "kpi"]
    bar = saved["layout"]["widgets"][1]
    assert bar["format"] == "percent"
    _, _, first = dl.convert_v1(server.chat_spec())
    assert saved["snapshot"]["data"] == first
    assert saved["agent"] == {"ref": REPORTER, "name": "reporter", "usable": True}


async def test_open_calls_no_model_and_refresh_writes_one_ledger_row(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    did = saved["id"]
    server.SCRIPT.reset()
    opened = (await client.get(f"{URL}/{did}")).json()
    assert opened["snapshot"]["id"] == saved["snapshot"]["id"]
    assert server.SCRIPT.calls == []
    assert (await _e2e(client, f"/ledger?dashboard={did}"))["rows"] == []

    status = await _refresh(client, did)
    assert status["last_refresh_status"] == "ok" and status["last_refresh_error"] is None
    fresh = (await client.get(f"{URL}/{did}")).json()
    assert fresh["snapshot"]["id"] == status["snapshot_id"] != saved["snapshot"]["id"]
    assert fresh["snapshot"]["data"] == server.refresh_data(1)
    assert fresh["snapshot"]["data"] != saved["snapshot"]["data"]
    ledger = (await _e2e(client, f"/ledger?dashboard={did}"))["rows"]
    assert len(ledger) == 1
    assert ledger[0]["source"] == "dashboard" and ledger[0]["ref_id"] == status["snapshot_id"]
    assert ledger[0]["model"] == server.MODEL_NAME and ledger[0]["requests"] == 1
    snaps = (await _e2e(client, f"/dashboards/{did}/snapshots"))["snapshots"]
    assert [s["id"] for s in snaps] == [status["snapshot_id"], saved["snapshot"]["id"]]
    assert snaps[0]["model"] == server.MODEL_NAME
    assert [c["kind"] for c in server.SCRIPT.calls] == ["refresh"]

    second = await _refresh(client, did)
    data = (await client.get(f"{URL}/{did}")).json()["snapshot"]["data"]
    assert second["last_refresh_status"] == "ok" and data == server.refresh_data(2)


async def test_bad_request_ends_invalid_data_and_keeps_the_old_data(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    r = await _patch(client, saved, refresh_prompt="bad: hand in something broken")
    assert r.status_code == 200, r.text
    status = await _refresh(client, saved["id"])
    assert (status["last_refresh_status"], status["last_refresh_error"]) == (
        "failed", "invalid_data")
    after = (await client.get(f"{URL}/{saved['id']}")).json()
    assert after["snapshot"] == saved["snapshot"]
    submits = [c for c in server.SCRIPT.calls if c["kind"] == "refresh"]
    # The first try and SUBMIT_RETRIES (3) retries, all refused.
    assert [c["answer"] for c in submits] == ["bad"] * (refresh.SUBMIT_RETRIES + 1)


async def test_slow_request_ends_timeout(world: Any, monkeypatch: Any) -> None:
    client = world.client
    saved = await _saved(client)
    monkeypatch.setattr(refresh, "REFRESH_SECONDS", 0.5)
    await _patch(client, saved, refresh_prompt="slow: take your time")
    status = await _refresh(client, saved["id"])
    assert (status["last_refresh_status"], status["last_refresh_error"]) == ("failed", "timeout")


async def test_text_request_ends_no_result(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    await _patch(client, saved, refresh_prompt="text: just tell me")
    status = await _refresh(client, saved["id"])
    assert (status["last_refresh_status"], status["last_refresh_error"]) == (
        "failed", "no_result")


async def test_edit_reorders_and_hides_and_a_stale_patch_is_409(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    widgets = [{"id": "w2", "hidden": False}, {"id": "w0", "hidden": True},
               {"id": "w1", "hidden": False}]
    r = await _patch(client, saved, widgets=widgets)
    assert r.status_code == 200, r.text
    again = (await client.get(f"{URL}/{saved['id']}")).json()
    assert [(w["id"], w["hidden"]) for w in again["layout"]["widgets"]] == [
        ("w2", False), ("w0", True), ("w1", False)]
    stale = await _patch(client, saved, title="From a second tab")
    assert stale.status_code == 409
    assert stale.json()["detail"] == "The dashboard was changed meanwhile: reload it"


async def test_age_makes_an_on_open_dashboard_stale(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    r = await _patch(client, saved, refresh_mode="on_open", stale_after_minutes=5)
    assert r.status_code == 200 and r.json()["stale"] is False
    aged = await _e2e(client, f"/dashboards/{saved['id']}/age?minutes=10", "POST")
    assert aged == {"aged": 1}
    opened = (await client.get(f"{URL}/{saved['id']}")).json()
    assert opened["stale"] is True and opened["refreshing"] is False
    (snap,) = (await _e2e(client, f"/dashboards/{saved['id']}/snapshots"))["snapshots"]
    taken = datetime.fromisoformat(snap["created_at"])
    assert taken < datetime.now(timezone.utc) - timedelta(minutes=9)
    assert await _e2e(client, "/dashboards/nope/age", "POST") == {"aged": 0}


async def test_later_layout_version_cannot_be_shown_but_is_listed_and_deleted(
        world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    assert await _e2e(client, f"/dashboards/{saved['id']}/later-version", "POST") == {
        "written": 1}
    r = await client.get(f"{URL}/{saved['id']}")
    assert r.status_code == 422
    assert r.json()["detail"] == "This dashboard cannot be shown in this version."
    assert [d["id"] for d in (await client.get(URL)).json()] == [saved["id"]]
    assert (await client.delete(f"{URL}/{saved['id']}")).status_code == 204


async def test_basic_user_does_not_see_the_developers_dashboard(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    basic = {"Cookie": "e2e_user=basic"}
    r = await client.get(f"{URL}/{saved['id']}", headers=basic)
    assert r.status_code == 404 and r.json()["detail"] == "No such dashboard"
    assert (await client.get(URL, headers=basic)).json() == []
    assert (await client.get(URL)).json()[0]["id"] == saved["id"]


async def test_wide_chat_dashboard_is_refused_at_save(world: Any) -> None:
    client = world.client
    file_id = await _chat_file(client, "Make me a wide dashboard")
    r = await client.post(f"{URL}/from-file", json={
        "file_id": file_id, "agent_ref": REPORTER, "refresh_prompt": "x"})
    assert r.status_code == 422
    assert r.json()["detail"] == "This dashboard has too many columns to be saved"


async def test_delete_removes_the_rows_and_the_snapshots(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    await _refresh(client, saved["id"])
    assert (await client.delete(f"{URL}/{saved['id']}")).status_code == 204
    assert (await _e2e(client, "/dashboards"))["dashboards"] == []
    assert (await _e2e(client, f"/dashboards/{saved['id']}/snapshots"))["snapshots"] == []
    assert (await client.get(f"{URL}/{saved['id']}")).status_code == 404


async def test_read_backs_hold_no_token(world: Any) -> None:
    client = world.client
    saved = await _saved(client)
    await _refresh(client, saved["id"])
    texts = [json.dumps(await _e2e(client, path)) for path in (
        "/dashboards", f"/dashboards/{saved['id']}/snapshots", "/ledger", "/model/calls")]
    for token in (server.token_for("dev"), server.token_for("basic")):
        assert all(token not in text for text in texts)
    assert all("Bearer" not in text for text in texts)


async def test_switching_users_by_cookie() -> None:
    control = server.control_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control),
                                 base_url=server.BASE) as client:
        r = await client.get(f"{server.E2E_PREFIX}/as/basic")
        assert r.status_code == 302 and "e2e_user=basic" in r.headers["set-cookie"]
        assert r.headers["location"] == "/"  # the web chat's page
        assert (await client.get(f"{server.E2E_PREFIX}/as/nobody")).status_code == 404


# ---------------------------------------------------------------------------
# The script and the wiring, without the app
# ---------------------------------------------------------------------------
def _info(*, output: bool) -> AgentInfo:
    outputs = [ToolDefinition(name="submit_data", parameters_json_schema={"type": "object"})]
    tools = [ToolDefinition(name="create_dashboard", parameters_json_schema={"type": "object"})]
    return AgentInfo(function_tools=[] if output else tools, allow_text_output=True,
                     output_tools=outputs if output else [], model_settings=None,
                     model_request_parameters=None, instructions=None)


def _refresh_request(text: str) -> ModelRequest:
    prompt = f"Current time (UTC): x\n\n<refresh-request>\n{text}\n</refresh-request>"
    return ModelRequest(parts=[UserPromptPart(content=prompt)])


def test_refresh_data_matches_the_contract_and_changes() -> None:
    _, contract, first = dl.convert_v1(server.chat_spec())
    for n in (1, 2, 7):
        assert validate(contract, server.refresh_data(n)) == []
    assert len({json.dumps(d) for d in (first, server.refresh_data(1),
                                        server.refresh_data(2))}) == 3
    assert validate(contract, server.BAD_DATA) != []


def test_wide_spec_is_too_wide_for_a_contract() -> None:
    from agents.json_schema_subset import SchemaError

    with pytest.raises(SchemaError):
        dl.convert_v1(server.wide_spec())


def test_script_paths() -> None:
    script = server.Script()
    chat = ModelRequest(parts=[UserPromptPart(content="a dashboard please")])
    kind, tool, args = script.decide([chat], _info(output=False))
    assert (kind, tool, args["title"]) == ("call", "create_dashboard",
                                          server.chat_spec()["title"])
    back = ModelRequest(parts=[ToolReturnPart(tool_name="create_dashboard",
                                              content={"file_id": "f"}, tool_call_id="1")])
    assert script.decide([chat, back], _info(output=False))[0] == "text"
    wide = ModelRequest(parts=[UserPromptPart(content="a wide dashboard")])
    assert len(script.decide([wide], _info(output=False))[2]["widgets"]) == 12
    hello = ModelRequest(parts=[UserPromptPart(content="hi")])
    assert script.decide([hello], _info(output=False))[0] == "text"

    good = script.decide([_refresh_request("Show the open items.")], _info(output=True))
    assert good == ("call", "submit_data", {"data": server.refresh_data(1)})
    bad = _refresh_request("bad one")
    assert script.decide([bad], _info(output=True))[2] == {"data": server.BAD_DATA}
    retry = ModelRequest(parts=[RetryPromptPart(content="no", tool_name="submit_data")])
    assert script.decide([bad, retry], _info(output=True))[2] == {"data": server.BAD_DATA}
    assert script.decide([_refresh_request("text only")], _info(output=True))[0] == "text"
    assert script.slow([_refresh_request("Slow please")], _info(output=True)) is True
    assert script.slow([_refresh_request("fast")], _info(output=True)) is False
    assert script.slow([chat], _info(output=False)) is False


def test_install_sets_the_deadline_and_the_model(monkeypatch: Any) -> None:
    import agents.registry as registry_mod
    import agents.shared as shared

    server.install(patch=monkeypatch.setattr)
    assert refresh.REFRESH_SECONDS == server.DEADLINE_SECONDS == 5
    assert server.SLOW_SECONDS > server.DEADLINE_SECONDS
    assert shared.get_model("anything") is server.MODEL
    assert registry_mod.get_model("x") is server.MODEL
    from agents.nexus.logged_model import NexusLoggedModel

    assert isinstance(server.MODEL, NexusLoggedModel)  # it feeds the usage ledger


def test_configure_env_points_at_the_throwaway_file() -> None:
    env: dict[str, str] = {"DATABASE_URL": "postgresql://elsewhere", "CHAT_DASHBOARDS": "0"}
    server.configure_env(env)
    assert env["DATABASE_URL"].endswith(server.DB_FILE.as_posix())
    assert "CHAT_DASHBOARDS" not in env and env["PUBLIC_BASE_URL"] == server.BASE
    assert server.PORT == 7936 and server.HOST == "127.0.0.1"


def test_server_is_test_only() -> None:
    """Nothing the app ships imports the e2e server, and the MTA build
    leaves ``tests/`` out of the archive."""
    shipped = [ROOT / "app.py", *(ROOT / "agents").rglob("*.py")]
    for path in shipped:
        assert "dashboards_stream_server" not in path.read_text(encoding="utf-8"), path
    mta = yaml.safe_load((ROOT / "mta.yaml").read_text(encoding="utf-8"))
    (module,) = [m for m in mta["modules"] if m.get("path") == "." and m["type"] == "python"]
    excluded = module.get("build-parameters", {}).get("ignore", [])
    assert any(str(item).rstrip("/") in ("tests", "tests/") for item in excluded), excluded


def test_slow_sleep_is_cancelled_by_the_deadline() -> None:
    async def run() -> None:
        async with asyncio.timeout(0.1):
            await server.Script().respond([_refresh_request("slow")], _info(output=True))

    with pytest.raises(TimeoutError):
        asyncio.run(run())
