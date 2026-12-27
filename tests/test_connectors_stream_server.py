"""The real-backend e2e server of the connector library works without a browser.

``tests/e2e/connectors_stream_server.py`` starts the real app with a scripted
``FunctionModel``, an in-memory Microsoft Graph and a fake Microsoft sign-in.
These tests drive the same wiring through the app's ASGI interface (no
browser, no socket): the admin creates two connectors on one client, the user
enables them and signs in once, a summary turn reads the mail and stores no
mail text, a reply is proposed with the recipients Graph holds and sent
exactly once, a meeting card is declined and one expires, Disconnect closes a
pending card, and an ``advanced`` entry stays away from a basic user and a
basic conversation. The Teams and SharePoint doubles
(``tests/e2e/connectors_stream_fakes_ms.py``) are driven the same way:
channel reads store no Teams text, a post and an upload are sent exactly once,
a PDF reaches the model as one ``BinaryContent`` and is not stored, a second
upload of one name is ``name_taken``.

The one difference from the server: there the token request of
``/oauth/callback`` goes over the loopback socket to the fake sign-in on the
same server; here ``agents.oauth2``'s ``httpx`` is a shim whose
``AsyncClient`` reaches the same ASGI app.

They also pin that the server is test-only: nothing the app ships imports it,
and the MTA build leaves ``tests/`` out of the archive.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_stream_server.py -q
"""

from __future__ import annotations

import json
import os
import re
import sys
import types
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "e2e"))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import connectors_stream_fakes_ms as ms  # noqa: E402
import connectors_stream_server as server  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402
import yaml  # noqa: E402
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo  # noqa: E402
from pydantic_ai.tools import ToolDefinition  # noqa: E402
from sqlalchemy import select  # noqa: E402

from agents import oauth2  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.db import (  # noqa: E402
    ChatConfirmation,
    ChatConversation,
    ChatMessage,
    ChatUserConnector,
    Connector,
    McpOAuthState,
    McpOAuthToken,
    SessionLocal,
    init_db,
)
from agents.registry import registry  # noqa: E402

pytestmark = pytest.mark.usefixtures("real_agents_and_mcp")

JSON = {"X-Requested-With": "XMLHttpRequest"}
TABLES = (ChatConfirmation, ChatUserConnector, McpOAuthToken, McpOAuthState, Connector,
          ChatMessage, ChatConversation)


async def _wipe() -> None:
    async with SessionLocal() as db:
        for model in TABLES:
            await db.execute(model.__table__.delete())
        await db.commit()


@pytest.fixture
async def world(monkeypatch: Any) -> Any:
    """The server's wiring through monkeypatch, an ASGI client on the real app
    as the server serves it (``E2EApp``), and the token request routed to it."""
    import app as app_module

    # Set here, not at import: other modules of a wider run set some of these
    # at their import (PUBLIC_BASE_URL moved the sign-in's redirect URI off
    # BASE), and monkeypatch gives the previous values back afterwards.
    for name, value in server.RUNTIME_ENV.items():
        monkeypatch.setenv(name, value)
    for name in server.RUNTIME_UNSET:
        monkeypatch.delenv(name, raising=False)
    idp = server.FakeIdp()
    graph = server.FakeGraph(idp.access_tokens)
    server.install(graph, patch=monkeypatch.setattr)
    await init_db()
    await _wipe()
    saved = registry._build
    await registry.reload()
    asgi = server.E2EApp(app_module.app, graph, idp)
    transport = httpx.ASGITransport(app=asgi)

    class _Client(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", transport)
            super().__init__(*args, **kwargs)

    shim = types.SimpleNamespace(**{k: getattr(httpx, k) for k in dir(httpx)
                                    if not k.startswith("__")})
    shim.AsyncClient = _Client
    monkeypatch.setattr(oauth2, "httpx", shim)
    async with httpx.AsyncClient(transport=transport, base_url=server.BASE,
                                 headers=JSON) as client:
        yield types.SimpleNamespace(client=client, graph=graph, idp=idp)
    await cf.drain()
    registry._build = saved
    await _wipe()


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for block in body.split("\n\n"):
        name = re.search(r"^event: (.+)$", block, re.MULTILINE)
        data = re.search(r"^data: (.+)$", block, re.MULTILINE)
        if name and data:
            out.append((name.group(1), json.loads(data.group(1))))
    return out


async def _turn(client: httpx.AsyncClient, cid: str, text: str) -> list[tuple[str, Any]]:
    r = await client.post(f"/chat/api/conversations/{cid}/messages", files={"text": (None, text)})
    assert r.status_code == 200, r.text
    events = _events(r.text)
    assert events[-1][0] == "done", events[-3:]
    return events


async def _admin_setup(client: httpx.AsyncClient) -> dict[str, str]:
    ids = {}
    for body in server.connector_bodies():
        r = await client.post("/admin/api/connectors", json=body)
        assert r.status_code == 201, r.text
        assert r.json()["problems"] == [] and r.json()["has_secret"] is True
        ids[body["slug"]] = r.json()["id"]
    return ids


async def _enable_and_sign_in(client: httpx.AsyncClient, ids: dict[str, str]) -> None:
    for cid in ids.values():
        r = await client.put(f"/chat/api/my/connectors/{cid}", json={"enabled": True})
        assert r.status_code == 200 and r.json()["status"] == "needs_sign_in"
    r = await client.get(f"/chat/api/my/connectors/{ids['work_mail']}/sign-in",
                         follow_redirects=True)
    assert r.status_code == 200 and "signed in" in r.text


async def _card(client: httpx.AsyncClient, cid: str, confirmation_id: str) -> dict[str, Any]:
    r = await client.get(f"/chat/api/conversations/{cid}/confirmations/{confirmation_id}")
    assert r.status_code == 200, r.text
    return r.json()


async def _decide(client, cid, card, decision) -> httpx.Response:
    return await client.post(f"/chat/api/conversations/{cid}/confirmations/{card['id']}",
                             json={"decision": decision, "digest": card["digest"]})


async def _conversation(client: httpx.AsyncClient, access: str = "basic") -> str:
    r = await client.post("/chat/api/conversations", json={"access": access})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


# ---------------------------------------------------------------------------
# The whole run
# ---------------------------------------------------------------------------
async def test_one_sign_in_connects_both(world: Any) -> None:
    client = world.client
    ids = await _admin_setup(client)
    await _enable_and_sign_in(client, ids)
    listed = (await client.get("/chat/api/my/connectors")).json()["connectors"]
    assert {(c["slug"], c["status"], c["account"]) for c in listed} == {
        ("work_calendar", "connected", server.ACCOUNT), ("work_mail", "connected", server.ACCOUNT)}
    steps = [e["step"] for e in world.idp.log]
    assert steps == ["authorize", "token"]
    token = world.idp.log[1]
    assert token["client_ok"] and token["pkce_ok"] and token["redirect_ok"]
    assert [(c["method"], c["path"]) for c in world.graph.calls] == [("GET", "/me")]


@pytest.fixture
def leftover_env(monkeypatch: Any) -> None:
    """What other test modules leave in the environment at their import
    (tests/test_run_activity.py, the workflow runner tests: PUBLIC_BASE_URL),
    plus switches a shell may hold; set before ``world``."""
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.example.com")
    monkeypatch.setenv("MCP_URL_ALLOWLIST", "other.example.com")
    monkeypatch.setenv("CHAT_CONNECTORS", "0")
    monkeypatch.setenv("AUTH_REQUIRED", "true")


async def test_world_does_not_depend_on_the_environment_it_finds(
        leftover_env: None, world: Any) -> None:
    """Failed in a wider run before the fixture set PUBLIC_BASE_URL itself: the
    sign-in's redirect URI followed another module's value and the fake
    sign-in refused it (400)."""
    client = world.client
    await _enable_and_sign_in(client, await _admin_setup(client))
    assert world.idp.log[1]["redirect_ok"]


async def test_summary_stores_no_mail_text(world: Any) -> None:
    client = world.client
    await _enable_and_sign_in(client, await _admin_setup(client))
    cid = await _conversation(client)
    events = await _turn(client, cid, "Please summarise my mail")
    tools = [d for e, d in events if e == "tool" and d.get("status") == "done"]
    assert [t["output"] for t in tools] == ["mail_search: 2 messages",
                                            "mail_read: 1 message, 53 chars"]
    async with SessionLocal() as db:
        rows = (await db.execute(select(ChatMessage).where(
            ChatMessage.conversation_id == cid))).scalars().all()
        stored = " ".join((r.parts_json or "") + (r.model_json or "") + (r.content or "")
                          for r in rows)
    assert "Summary: 2 messages" in stored
    for marker in server.SECRET_MARKERS:
        assert marker not in stored, marker


async def test_reply_goes_to_the_recipients_graph_holds_once(world: Any) -> None:
    client = world.client
    await _enable_and_sign_in(client, await _admin_setup(client))
    cid = await _conversation(client)
    events = await _turn(client, cid, "Please reply to bob@example.org that Friday works")
    (card,) = [d for e, d in events if e == "confirm"]
    to = [f["value"] for f in card["fields"] if f["label"] == "To"]
    assert to == [["bob.reply@example.org"]] or to == ["bob.reply@example.org"]
    world.graph.reset()
    r = await _decide(client, cid, card, "confirm")
    assert r.status_code == 200, r.text
    await cf.drain()
    assert (await _card(client, cid, card["id"]))["outcome"]["code"] == "sent"
    (write,) = world.graph.writes()
    assert write["path"] == f"/me/messages/{server.MESSAGE_2}/reply"
    assert write["body"]["message"]["toRecipients"] == [
        {"emailAddress": {"address": "bob.reply@example.org"}}]
    again = await _decide(client, cid, card, "confirm")
    assert again.status_code == 409
    assert len(world.graph.writes()) == 1
    told = await _turn(client, cid, "What happened with my requests?")
    answer = "".join(d.get("delta", "") for e, d in told if e == "text")
    assert card["id"] in answer and "carried out" in answer


async def test_meeting_declined_and_expired_send_nothing(world: Any) -> None:
    client = world.client
    await _enable_and_sign_in(client, await _admin_setup(client))
    cid = await _conversation(client)
    world.graph.reset()
    (card,) = [d for e, d in await _turn(client, cid, "Plan a meeting with Carol")
               if e == "confirm"]
    assert (await _decide(client, cid, card, "decline")).status_code == 200
    (late,) = [d for e, d in await _turn(client, cid, "Plan a meeting again") if e == "confirm"]
    aged = await client.post(f"/_e2e/confirmations/{late['id']}/age")
    assert aged.json() == {"aged": 1}
    refused = await _decide(client, cid, late, "confirm")
    assert refused.status_code == 409 and refused.json()["detail"] == cf.EXPIRED_TEXT
    assert (await _card(client, cid, late["id"]))["status"] == "expired"
    assert world.graph.writes() == []


async def test_disconnect_closes_the_pending_card(world: Any) -> None:
    client = world.client
    ids = await _admin_setup(client)
    await _enable_and_sign_in(client, ids)
    cid = await _conversation(client)
    (card,) = [d for e, d in await _turn(client, cid, "Plan a meeting") if e == "confirm"]
    r = await client.delete(f"/chat/api/my/connectors/{ids['work_mail']}/sign-in")
    assert sorted(r.json()["disconnected"]) == sorted(ids.values())
    listed = (await client.get("/chat/api/my/connectors")).json()["connectors"]
    assert {c["status"] for c in listed} == {"needs_sign_in"}
    after = await _card(client, cid, card["id"])
    assert (after["status"], after["outcome"]["code"]) == ("expired", "disconnected")
    async with SessionLocal() as db:
        assert (await db.execute(select(McpOAuthToken))).scalars().all() == []


async def test_advanced_entry_is_not_for_basic(world: Any) -> None:
    client = world.client
    ids = await _admin_setup(client)
    body = {**server.connector_bodies()[0], "slug": "team_mail", "audience": "advanced",
            "name": "Team mail"}
    made = (await client.post("/admin/api/connectors", json=body)).json()
    await _enable_and_sign_in(client, {**ids, "team_mail": made["id"]})
    basic = await _conversation(client, "basic")
    said = "".join(d.get("delta", "") for e, d in await _turn(client, basic, "Which tools?")
                   if e == "text")
    assert "work_mail_mail_search" in said and "team_mail" not in said
    advanced = await _conversation(client, "advanced")
    said = "".join(d.get("delta", "") for e, d in await _turn(client, advanced, "Which tools?")
                   if e == "text")
    assert "team_mail_mail_search" in said
    client.cookies.set("e2e_user", "basic")
    listed = (await client.get("/chat/api/my/connectors")).json()["connectors"]
    assert {c["slug"] for c in listed} == {"work_mail", "work_calendar"}
    r = await client.put(f"/chat/api/my/connectors/{made['id']}", json={"enabled": True})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# The pieces
# ---------------------------------------------------------------------------
async def test_graph_refuses_an_unknown_token() -> None:
    graph = server.FakeGraph(set())
    async with httpx.AsyncClient(transport=graph.transport) as client:
        r = await client.get("https://graph.microsoft.com/v1.0/me",
                             headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert graph.calls[0]["authorized"] is False


def test_scope_echo_is_microsofts() -> None:
    echoed = server.FakeIdp.echo_scope("offline_access openid profile User.Read Mail.Send")
    assert echoed == ("https://graph.microsoft.com/User.Read "
                      "https://graph.microsoft.com/Mail.Send")


def test_validator_reads_only_its_own_tokens() -> None:
    validator = server.E2EValidator()
    dev = validator.validate(server.token_for("dev"))
    basic = validator.validate(server.token_for("basic"))
    assert validator.has_scope(dev, "developer") and not validator.has_scope(basic, "developer")
    import jwt
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        validator.validate(jwt.encode({"user_uuid": "x"}, key=None, algorithm="none"))


def _info(*names: str) -> AgentInfo:
    tools = [ToolDefinition(name=n, parameters_json_schema={"type": "object"}) for n in names]
    return AgentInfo(function_tools=tools, allow_text_output=True, output_tools=[],
                     model_settings=None, model_request_parameters=None, instructions=None)


def test_script_reads_then_proposes_the_reply() -> None:
    info = _info("work_mail_mail_search", "work_mail_mail_read", "work_mail_mail_send_reply")
    ask = ModelRequest(parts=[UserPromptPart(content="reply to Bob")])
    assert server.decide([ask], info)[:2] == ("call", "work_mail_mail_search")
    listed = {"messages": [{"id": server.MESSAGE_1}, {"id": server.MESSAGE_2}]}
    back = ModelRequest(parts=[ToolReturnPart(tool_name="work_mail_mail_search",
                                              content=listed, tool_call_id="1")])
    kind, tool, args = server.decide([ask, back], info)
    assert (kind, tool, args["message_id"]) == ("call", "work_mail_mail_send_reply",
                                                server.MESSAGE_2)


def test_script_without_connectors_says_so() -> None:
    ask = ModelRequest(parts=[UserPromptPart(content="Please summarise my mail")])
    assert server.decide([ask], _info())[0:2] == (
        "text", "No mail connector is available in this turn.")


def test_server_is_test_only() -> None:
    """Nothing the app ships imports the e2e server, and the MTA build
    leaves ``tests/`` out of the archive."""
    shipped = [ROOT / "app.py", *(ROOT / "agents").rglob("*.py")]
    for path in shipped:
        text = path.read_text(encoding="utf-8")
        assert "connectors_stream_server" not in text, path
        assert "connectors_stream_fakes_ms" not in text, path
    mta = yaml.safe_load((ROOT / "mta.yaml").read_text(encoding="utf-8"))
    (module,) = [m for m in mta["modules"] if m.get("path") == "." and m["type"] == "python"]
    excluded = module.get("build-parameters", {}).get("ignore", [])
    assert any(str(item).rstrip("/") in ("tests", "tests/") for item in excluded), excluded


# ---------------------------------------------------------------------------
# Teams and SharePoint (connectors_stream_fakes_ms.py)
# ---------------------------------------------------------------------------
MS_MARKERS = (*server.SECRET_MARKERS, *ms.SECRET_MARKERS)


async def _ms_setup(client: httpx.AsyncClient) -> dict[str, str]:
    """Mail, calendar, Teams and SharePoint on one app registration, enabled
    and signed in once."""
    ids = await _admin_setup(client)
    for body in ms.connector_bodies(server.TENANT, server.CLIENT_ID, server.CLIENT_SECRET):
        r = await client.post("/admin/api/connectors", json=body)
        assert r.status_code == 201, r.text
        ids[body["slug"]] = r.json()["id"]
    await _enable_and_sign_in(client, ids)
    return ids


async def _stored(cid: str) -> str:
    async with SessionLocal() as db:
        rows = (await db.execute(select(ChatMessage).where(
            ChatMessage.conversation_id == cid))).scalars().all()
    return " ".join((r.parts_json or "") + (r.model_json or "") + (r.content or "")
                    for r in rows)


def _said(events: list[tuple[str, Any]]) -> str:
    return "".join(d.get("delta", "") for e, d in events if e == "text")


def _outputs(events: list[tuple[str, Any]]) -> list[str]:
    return [d["output"] for e, d in events if e == "tool" and d.get("status") == "done"]


async def test_one_sign_in_asks_the_union_of_four_entries(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    (authorize,) = [e for e in world.idp.log if e["step"] == "authorize"]
    scope = set(authorize["scope"].split())
    assert {"Mail.Send", "Calendars.ReadWrite", "ChannelMessage.Read.All", "ChannelMessage.Send",
            "Chat.Read", "ChatMessage.Send", "Sites.Read.All", "Files.ReadWrite.All"} <= scope
    listed = (await client.get("/chat/api/my/connectors")).json()["connectors"]
    assert {c["status"] for c in listed} == {"connected"}


async def test_channel_read_stores_no_teams_text(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    events = await _turn(client, cid, "Show the latest channel messages")
    assert _outputs(events) == ["teams_list_teams: 2 teams", "teams_list_channels: 1 channels",
                                "teams_read_channel: 2 messages"]
    assert "Read 2 channel messages (2 skipped)." in _said(events)
    paths = [c["path"] for c in world.graph.calls if c["method"] == "GET"]
    assert f"/teams/{ms.TEAM_ID}/channels/{ms.CHANNEL_ID}/messages" in paths
    stored = await _stored(cid)
    for marker in MS_MARKERS:
        assert marker not in stored, marker


async def test_channel_post_is_sent_once(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    events = await _turn(client, cid, "Post in the channel that the build is green")
    (card,) = [d for e, d in events if e == "confirm"]
    shown = json.dumps(card)
    assert "TEAM-NAME-MARKER Project team" in shown and "CHANNEL-NAME-MARKER General" in shown
    assert (await _decide(client, cid, card, "confirm")).status_code == 200
    await cf.drain()
    assert (await _card(client, cid, card["id"]))["outcome"]["code"] == "posted"
    assert world.graph.ms.teams.posts == [{
        "path": f"/teams/{ms.TEAM_ID}/channels/{ms.CHANNEL_ID}/messages",
        "content_type": "text", "text": ms.POST_TEXT}]
    assert (await _decide(client, cid, card, "confirm")).status_code == 409
    assert len(world.graph.ms.teams.posts) == 1
    read_back = (await client.get("/_e2e/ms/posts")).json()["posts"]
    assert len(read_back) == 1
    stored = await _stored(cid)
    for marker in MS_MARKERS:
        assert marker not in stored, marker


async def test_channel_reply_card_shows_the_parent_and_posts_once(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    (card,) = [d for e, d in await _turn(client, cid, "Write a channel reply to the release note")
               if e == "confirm"]
    assert "TEAMS-MSG-MARKER-1" in json.dumps(card)  # the parent's preview, read by the server
    assert (await _decide(client, cid, card, "confirm")).status_code == 200
    await cf.drain()
    assert (await _card(client, cid, card["id"]))["outcome"]["code"] == "posted"
    (post,) = world.graph.ms.teams.posts
    assert post["path"].endswith(f"/messages/{ms.MSG_1}/replies")
    assert (post["content_type"], post["text"]) == ("text", ms.REPLY_TEXT)
    stored = await _stored(cid)
    for marker in MS_MARKERS:
        assert marker not in stored, marker


async def test_declined_chat_message_sends_nothing(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    (card,) = [d for e, d in await _turn(client, cid, "Send a chat message about lunch")
               if e == "confirm"]
    assert "CHAT-TOPIC-MARKER Lunch" in json.dumps(card)
    assert (await _decide(client, cid, card, "decline")).status_code == 200
    await cf.drain()
    assert (await _card(client, cid, card["id"]))["status"] == "declined"
    assert world.graph.ms.teams.posts == []


async def test_docx_is_read_in_two_parts(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    events = await _turn(client, cid, "Read the docx")
    outputs = _outputs(events)
    assert len(outputs) == 2 and all(o.startswith("files_read: 1 file, ") for o in outputs)
    assert "in 2 parts" in _said(events)
    assert len(world.graph.ms.files.downloads) == 1  # the second part from the turn's cache
    stored = await _stored(cid)
    for marker in MS_MARKERS:
        assert marker not in stored, marker


async def test_short_pdf_reaches_the_model_once_and_is_not_stored(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    events = await _turn(client, cid, "Read the short pdf")
    assert _outputs(events) == ["files_read: pdf, 3 pages"]
    assert "I received 1 PDF file(s) with 3 pages." in _said(events)
    stored = (await client.get(f"/_e2e/conversations/{cid}/stored")).json()["messages"]
    model_json = "".join(m["model_json"] or "" for m in stored)
    assert '"binary"' not in model_json and "not kept in the conversation" in model_json
    for marker in MS_MARKERS:
        assert marker not in model_json, marker


async def test_long_pdf_other_site_and_page(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    said = _said(await _turn(client, cid, "Read the long pdf"))
    assert said.endswith("answered file_too_large.")
    said = _said(await _turn(client, cid, "Read the file on the other site"))
    assert said.endswith("answered site_not_allowed.")
    events = await _turn(client, cid, "Read the site page")
    assert _outputs(events)[0].startswith("files_read_page: 1 page, ")
    assert "1 web parts skipped" in _said(events)
    said = _said(await _turn(client, cid, "Search files about the project"))
    assert said == "Found 3 files; 2 outside the allowed sites."
    stored = await _stored(cid)
    for marker in MS_MARKERS:
        assert marker not in stored, marker


async def test_upload_once_then_name_taken(world: Any) -> None:
    client = world.client
    await _ms_setup(client)
    cid = await _conversation(client)
    (card,) = [d for e, d in await _turn(client, cid, "Upload a budget workbook")
               if e == "confirm"]
    shown = json.dumps(card)
    assert ms.SITE in shown and "/Reports" in shown and "Budget overview.xlsx" in shown
    assert (await _decide(client, cid, card, "confirm")).status_code == 200
    await cf.drain()
    assert (await _card(client, cid, card["id"]))["outcome"]["code"] == "uploaded"
    assert (await _decide(client, cid, card, "confirm")).status_code == 409
    (again,) = [d for e, d in await _turn(client, cid, "Upload the budget workbook again")
                if e == "confirm"]
    assert (await _decide(client, cid, again, "confirm")).status_code == 200
    await cf.drain()
    assert (await _card(client, cid, again["id"]))["outcome"]["code"] == "name_taken"
    puts = (await client.get("/_e2e/ms/puts")).json()["puts"]
    assert [(p["name"], p["conflict"], p["status"]) for p in puts] == [
        ("Budget overview.xlsx", "fail", 201), ("Budget overview.xlsx", "fail", 409)]
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert [p["content_type"] for p in puts] == [xlsx, xlsx]


async def test_entry_without_channel_reads_offers_no_channel_tools(world: Any) -> None:
    client = world.client
    ids = await _admin_setup(client)
    body = ms.chats_only_body(server.TENANT, server.CLIENT_ID, server.CLIENT_SECRET)
    made = (await client.post("/admin/api/connectors", json=body)).json()
    await _enable_and_sign_in(client, {**ids, "chat_teams": made["id"]})
    (authorize,) = [e for e in world.idp.log if e["step"] == "authorize"]
    assert "ChannelMessage.Read.All" not in authorize["scope"]
    cid = await _conversation(client)
    said = _said(await _turn(client, cid, "Which tools?"))
    assert "chat_teams_teams_list_chats" in said and "chat_teams_teams_list_teams" in said
    assert "teams_read_channel" not in said and "teams_reply_message" not in said
    assert "teams_post_message" not in said


# -- the doubles alone --------------------------------------------------------
async def test_files_double_refuses_a_put_without_fail_and_a_second_name() -> None:
    files = ms.FakeFiles()
    route = lambda q: files.route(  # noqa: E731
        "PUT", f"/drives/{ms.DRIVE}/items/{ms.FOLDER_ITEM}:/a.txt:/content", q, None, b"x",
        "text/plain")
    assert route({}).status_code == 400
    assert route({"@microsoft.graph.conflictBehavior": "fail"}).status_code == 201
    assert route({"@microsoft.graph.conflictBehavior": "fail"}).status_code == 409
    assert [p["status"] for p in files.puts] == [400, 201, 409]


async def test_teams_double_refuses_a_post_without_content_or_with_another_type() -> None:
    teams = ms.FakeTeams()
    path = f"/teams/{ms.TEAM_ID}/channels/{ms.CHANNEL_ID}/messages"
    for body in (None, {}, {"body": {"contentType": "text", "content": ""}},
                 {"body": {"contentType": "markdown", "content": "x"}},
                 {"body": {"content": "x"}}):
        assert teams.route("POST", path, {}, body).status_code == 400, body
    assert teams.posts == []
    for kind in ("text", "html"):
        ok = teams.route("POST", path, {}, {"body": {"contentType": kind, "content": "x"}})
        assert ok.status_code == 201
    assert [p["content_type"] for p in teams.posts] == ["text", "html"]


@pytest.mark.parametrize("method, path", [
    ("GET", f"/teams/{ms.TEAM_ID}/unknown"), ("DELETE", f"/teams/{ms.TEAM_ID}"),
    ("GET", f"/drives/{ms.DRIVE}/root/children"), ("PATCH", f"/drives/{ms.DRIVE}/items/x"),
])
async def test_ms_doubles_answer_404_for_paths_they_do_not_handle(method: str, path: str) -> None:
    fakes = ms.MsFakes()
    request = httpx.Request(method, "https://graph.microsoft.com/v1.0" + path)
    answer = fakes.route(request, path, None)
    assert answer is not None and answer.status_code == 404


async def test_download_host_needs_no_token_and_knows_its_files() -> None:
    files = ms.FakeFiles()
    async with httpx.AsyncClient(transport=files.download_transport) as client:
        url = f"https://{ms.HOST}/_layouts/15/download.aspx?UniqueId={ms.PDF3_ITEM}"
        assert (await client.get(url)).content.startswith(b"%PDF")
        assert (await client.get(url, headers={"Authorization": "Bearer x"})).status_code == 404
        assert (await client.get(url.replace(ms.PDF3_ITEM, "nope"))).status_code == 404


def test_script_teams_post_lists_then_proposes() -> None:
    info = _info("work_teams_teams_list_teams", "work_teams_teams_list_channels",
                 "work_teams_teams_read_channel", "work_teams_teams_post_message")
    ask = ModelRequest(parts=[UserPromptPart(content="post in the channel")])
    assert server.decide([ask], info)[:2] == ("call", "work_teams_teams_list_teams")
    teams = ModelRequest(parts=[ToolReturnPart(
        tool_name="work_teams_teams_list_teams", content={"teams": [{"id": ms.TEAM_ID}]},
        tool_call_id="1")])
    channels = ModelRequest(parts=[ToolReturnPart(
        tool_name="work_teams_teams_list_channels",
        content={"channels": [{"id": ms.CHANNEL_ID}]}, tool_call_id="2")])
    kind, tool, args = server.decide([ask, teams, channels], info)
    assert (kind, tool) == ("call", "work_teams_teams_post_message")
    assert (args["team_id"], args["channel_id"]) == (ms.TEAM_ID, ms.CHANNEL_ID)


def test_script_keeps_the_prompt_after_a_tool_pdf() -> None:
    from pydantic_ai.messages import BinaryContent

    info = _info("work_files_files_read")
    ask = ModelRequest(parts=[UserPromptPart(content="read the short pdf")])
    back = ModelRequest(parts=[
        ToolReturnPart(tool_name="work_files_files_read", content={"pages": 3},
                       tool_call_id="1"),
        UserPromptPart(content=["files_read x: the PDF follows", BinaryContent(
            data=b"%PDF-1.4", media_type="application/pdf", identifier="tool:sharepoint:x")])])
    assert server.decide([ask, back], info) == (
        "text", "I received 1 PDF file(s) with 3 pages.", None)


def test_script_without_files_connector_says_so() -> None:
    ask = ModelRequest(parts=[UserPromptPart(content="read the docx")])
    assert server.decide([ask], _info())[:2] == (
        "text", "No SharePoint connector is available in this turn.")
