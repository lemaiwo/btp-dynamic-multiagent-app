"""The connector type ``teams``, its read tools (``agents/connectors/graph_teams.py``),
on an ``httpx.MockTransport`` that stands in for Microsoft Graph. The answers
are written from the Graph v1.0 reference (shapes only, synthetic values).

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_graph_teams.py -q
"""

# The turn harness's fixtures are imported by name and taken as parameters.
# ruff: noqa: F811

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.auth import current_principal  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.connectors import graph_teams as gt  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.connectors import teams_contract as tc  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import SessionLocal, upsert_user_token  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402
from tests.connectors_turn_helpers import (  # noqa: E402,F401
    ALICE,
    Script,
    _clean,
    client,
    orchestrator,
    stored_model_json,
    turn,
)

GRAPH = gh.GRAPH_BASE
TEAM = "00000000-0000-0000-0000-0000000000a1"
TEAM2 = "00000000-0000-0000-0000-0000000000a2"
CHANNEL = "19:abc@thread.tacv2"
CHANNEL_SEGMENT = "19%3Aabc%40thread.tacv2"
CHAT = "19:abc@thread.v2"
CHAT_SEGMENT = "19%3Aabc%40thread.v2"
MSG = "1616991463150"
# Text Teams holds: it must never reach a log line or an error.
MESSAGE_TEXT = "Quarter numbers marker-teams-4417"
SENDER = "Sender marker-name-2290"
TEAM_NAME = "Team marker-team-8812"


# ---------------------------------------------------------------------------
# The fake Graph
# ---------------------------------------------------------------------------
class _Raising(httpx.AsyncByteStream):
    """An error body that fails when anybody reads it."""

    async def __aiter__(self):
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover


class FakeGraph:
    """Routes by method and path; each route is a list of answers taken in
    order (the last one repeats). Records every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Any]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, path: str, *answers: Any, method: str = "GET") -> None:
        self.routes[(method, path)] = list(answers)

    def sent(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/v1.0" + path]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers.get("authorization") == "Bearer token-alice"
        path = request.url.path.removeprefix("/v1.0")
        answers = self.routes.get((request.method, path))
        if not answers:
            return httpx.Response(404, stream=_Raising())
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, stream=_Raising(),
                                  headers={"retry-after": "1"} if answer == 429 else {})
        return httpx.Response(200, json=answer)


class _StaticAuth(httpx.Auth):
    def auth_flow(self, request):
        request.headers["Authorization"] = "Bearer token-alice"
        yield request


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(gh, "sleep", no_sleep)
    fake.waits = waits  # type: ignore[attr-defined]
    return fake


@pytest.fixture(autouse=True)
async def _principal():
    token = current_principal.set(ALICE)
    yield
    current_principal.reset(token)


def config(**extra: Any) -> dict[str, Any]:
    cfg = {"tenant": h.TENANT, "client_id": h.CLIENT, "allow_channel_read": True}
    cfg.update(extra)
    return cfg


def context(**extra: Any) -> SimpleNamespace:
    closers: list[Any] = []
    return SimpleNamespace(config=config(**extra), sign_in_key="connector:microsoft:x",
                           owner=ALICE, slug="work_teams", closers=closers,
                           on_close=closers.append)


def tools(**extra: Any) -> gt.TeamsTools:
    return gt.TeamsTools(gh.GraphClient(_StaticAuth()), context(**extra))


def message(mid: str = MSG, **extra: Any) -> dict[str, Any]:
    data = {
        "id": mid, "messageType": "message", "deletedDateTime": None,
        "createdDateTime": "2026-12-20T09:00:00.123Z", "importance": "normal",
        "from": {"user": {"id": "u1", "displayName": SENDER}, "application": None},
        "body": {"contentType": "text", "content": MESSAGE_TEXT},
        "attachments": [],
    }
    data.update(extra)
    return data


def messages_path(team: str = TEAM, channel: str = CHANNEL) -> str:
    return f"/teams/{team}/channels/{channel}/messages"


def error_code(result: dict[str, Any]) -> str:
    return result["error"]["code"]


# ---------------------------------------------------------------------------
# Teams and channels
# ---------------------------------------------------------------------------
async def test_list_teams_reads_joined_teams_with_select(graph):
    graph.on("/me/joinedTeams", {"value": [
        {"id": TEAM, "displayName": "Ops\u202e team", "description": "d" * 300},
        {"id": TEAM2, "displayName": "Second", "description": None},
    ]})
    result = await tools().teams_list_teams()
    (sent,) = graph.sent("/me/joinedTeams")
    assert sent.url.params["$select"] == "id,displayName,description"
    assert result["filtered_out"] == 0
    first, second = result["teams"]
    assert first["id"] == TEAM and first["name"] == "Ops team"
    assert len(first["description"]) == tc.DESCRIPTION_MAX
    assert first["description"].endswith(tc.CUT_MARK)
    assert second == {"id": TEAM2, "name": "Second", "description": ""}


async def test_list_teams_keeps_only_pinned_teams_and_counts_the_rest(graph):
    graph.on("/me/joinedTeams", {"value": [{"id": TEAM, "displayName": "A"},
                                           {"id": TEAM2.upper(), "displayName": "B"}]})
    result = await tools(teams=[TEAM2]).teams_list_teams()
    assert [t["id"] for t in result["teams"]] == [TEAM2.upper()]
    assert result["filtered_out"] == 1


async def test_list_teams_follows_next_links_on_graph(graph):
    link = GRAPH + "/me/joinedTeams?$skiptoken=page2"
    graph.on("/me/joinedTeams",
             {"value": [{"id": TEAM, "displayName": "A"}], "@odata.nextLink": link},
             {"value": [{"id": TEAM2, "displayName": "B"}]})
    result = await tools().teams_list_teams()
    assert [t["id"] for t in result["teams"]] == [TEAM, TEAM2]
    assert "more" not in result
    assert graph.requests[1].url.params["$skiptoken"] == "page2"


async def test_list_channels_reads_the_teams_channels(graph):
    graph.on(f"/teams/{TEAM}/channels", {"value": [
        {"id": CHANNEL, "displayName": "General", "description": "Main",
         "membershipType": "standard"},
        {"id": "19:def@thread.tacv2", "displayName": "Private", "description": None,
         "membershipType": "weird"},
    ]})
    result = await tools().teams_list_channels(TEAM)
    (sent,) = graph.sent(f"/teams/{TEAM}/channels")
    assert sent.url.params["$select"] == "id,displayName,description,membershipType"
    assert result == {"team_id": TEAM, "channels": [
        {"id": CHANNEL, "name": "General", "description": "Main", "membership": "standard"},
        {"id": "19:def@thread.tacv2", "name": "Private", "description": "",
         "membership": None}]}


async def test_a_team_outside_the_pins_sends_nothing(graph):
    t = tools(teams=[TEAM2])
    for result in (await t.teams_list_channels(TEAM),
                   await t.teams_read_channel(TEAM, CHANNEL),
                   await t.teams_read_replies(TEAM, CHANNEL, MSG)):
        assert result["error"] == {"code": "team_not_allowed",
                                   "message": tc.ERROR_MESSAGES["team_not_allowed"]}
    assert graph.requests == []


async def test_ids_not_of_the_id_form_are_refused_without_echo(graph):
    t = tools()
    for result in (await t.teams_list_channels("../me"),
                   await t.teams_read_channel(TEAM, "a/b"),
                   await t.teams_read_replies(TEAM, CHANNEL, ".."),
                   await t.teams_read_channel(TEAM, CHANNEL, limit=51),
                   await t.teams_read_channel(TEAM, CHANNEL, limit=True)):
        assert error_code(result) == "invalid_argument"
        assert "../me" not in json.dumps(result) and "a/b" not in json.dumps(result)
    assert graph.requests == []


# ---------------------------------------------------------------------------
# Channel messages
# ---------------------------------------------------------------------------
async def test_read_channel_reads_messages_with_top_and_one_segment_ids(graph):
    graph.on(messages_path(), {"value": [
        message(attachments=[{"id": "a"}, {"id": "b"}], importance="high"),
        message("2", messageType="systemEventMessage"),
        message("3", deletedDateTime="2026-12-20T10:00:00Z"),
        message("4", importance="other", **{"from": None}),
    ]})
    result = await tools().teams_read_channel(TEAM, CHANNEL, limit=5)
    (sent,) = graph.sent(messages_path())
    assert CHANNEL_SEGMENT in sent.url.raw_path.decode()
    assert sent.url.params["$top"] == "5" and "$expand" not in sent.url.params
    assert result["skipped"] == 2 and result["next_cursor"] is None
    first, last = result["messages"]
    assert first == {"id": MSG, "from": SENDER, "created": "2026-12-20T09:00:00.123Z",
                     "text": MESSAGE_TEXT, "attachments": 2, "importance": "high"}
    assert last["from"] == "" and last["importance"] == "normal"


async def test_a_message_from_an_application_names_it(graph):
    graph.on(messages_path(), {"value": [message(**{"from": {
        "user": None, "application": {"displayName": "Bot\u200b app"}}})]})
    result = await tools().teams_read_channel(TEAM, CHANNEL)
    assert result["messages"][0]["from"] == "Bot app"


async def test_html_with_mentions_images_and_script_becomes_text(graph):
    html = ('<div><p>Hi <at id="0">Jane Doe</at>,</p>'
            '<img src="https://evil.example.com/x.png" alt="pic">'
            '<script>alert("x")</script><attachment id="a1"></attachment>'
            '<p>see&nbsp;the &amp; plan</p></div>')
    graph.on(messages_path(), {"value": [message(body={"contentType": "html",
                                                       "content": html})]})
    result = await tools().teams_read_channel(TEAM, CHANNEL)
    text = result["messages"][0]["text"]
    assert text.startswith("Hi Jane Doe,") and "the & plan" in text
    assert "<" not in text and "alert" not in text and "evil.example.com" not in text


async def test_a_long_message_is_cut_with_a_mark(graph):
    graph.on(messages_path(), {"value": [message(body={"contentType": "text",
                                                       "content": "x" * 9000})]})
    text = (await tools().teams_read_channel(TEAM, CHANNEL))["messages"][0]["text"]
    assert len(text) == tc.SHOWN_TEXT_MAX and text.endswith(" …[cut]")


async def test_read_replies_reads_the_messages_replies(graph):
    path = messages_path() + f"/{MSG}/replies"
    graph.on(path, {"value": [message("1616991463151")]})
    result = await tools().teams_read_replies(TEAM, CHANNEL, MSG, limit=3)
    (sent,) = graph.sent(path)
    assert sent.url.params["$top"] == "3"
    assert [m["id"] for m in result["messages"]] == ["1616991463151"]
    assert result["skipped"] == 0 and result["next_cursor"] is None


async def test_a_next_link_becomes_a_cursor_that_reads_the_next_page(graph):
    link = GRAPH + messages_path() + "?$top=2&$skiptoken=abc"
    graph.on(messages_path(), {"value": [message("1")], "@odata.nextLink": link},
             {"value": [message("2")]})
    t = tools()
    first = await t.teams_read_channel(TEAM, CHANNEL, limit=2)
    assert first["next_cursor"] == "c1"
    assert link not in json.dumps(first) and "skiptoken" not in json.dumps(first)
    second = await t.teams_read_channel(TEAM, CHANNEL, limit=2, cursor="c1")
    assert [m["id"] for m in second["messages"]] == ["2"]
    assert second["next_cursor"] is None
    assert graph.requests[1].url.params["$skiptoken"] == "abc"


async def test_a_next_link_off_graph_is_a_provider_error(graph):
    graph.on(messages_path(), {"value": [message()],
                               "@odata.nextLink": "https://evil.example.com/v1.0/x"})
    result = await tools().teams_read_channel(TEAM, CHANNEL)
    assert error_code(result) == "provider_error"
    assert "evil" not in json.dumps(result)


async def test_unknown_or_foreign_cursors_are_refused(graph):
    link = GRAPH + messages_path() + "?$skiptoken=abc"
    graph.on(messages_path(), {"value": [message()], "@odata.nextLink": link})
    t = tools(allow_chats=True)
    assert (await t.teams_read_channel(TEAM, CHANNEL))["next_cursor"] == "c1"
    sent_before = len(graph.requests)
    for result in (await t.teams_read_channel(TEAM, CHANNEL, cursor="c99"),
                   await t.teams_read_channel(TEAM, CHANNEL, cursor="next"),
                   await t.teams_read_chat(CHAT, cursor="c1"),
                   await t.teams_read_replies(TEAM, CHANNEL, MSG, cursor="c1"),
                   await t.teams_read_channel(TEAM, "19:other@thread.tacv2", cursor="c1")):
        assert result["error"]["code"] == "invalid_argument"
        assert result["error"]["argument"] == "cursor"
        assert result["error"]["rule"] == tc.CURSOR_RULE
    assert len(graph.requests) == sent_before


def test_cursors_keep_at_most_fifty_the_oldest_dropped():
    cursors = gt.Cursors()
    names = [cursors.add(("read_channel", TEAM), f"{GRAPH}/x?p={i}") for i in range(51)]
    assert names[0] == "c1" and names[-1] == "c51"
    assert cursors.get("c1", ("read_channel", TEAM)) is None
    assert cursors.get("c51", ("read_channel", TEAM)) == f"{GRAPH}/x?p=50"
    assert cursors.get("c51", ("read_chat", CHAT)) is None


async def test_a_result_over_the_cap_is_refused_and_leaves_no_cursor(graph):
    link = GRAPH + messages_path() + "?$skiptoken=abc"
    graph.on(messages_path(), {"value": [message(str(i), body={
        "contentType": "text", "content": "y" * 4000}) for i in range(1, 21)],
        "@odata.nextLink": link})
    t = tools()
    result = await t.teams_read_channel(TEAM, CHANNEL)
    assert result["error"]["code"] == "result_too_large"
    assert result["error"]["hint"] == "retry with a smaller limit"
    assert t.cursors.get("c1", ("teams_read_channel", TEAM, CHANNEL)) is None


def test_cursor_numbers_stop_at_9999():
    cursors = gt.Cursors()
    cursors._count = 9998
    assert cursors.add(("read_channel", TEAM), f"{GRAPH}/x?p=1") == "c9999"
    assert cursors.add(("read_channel", TEAM), f"{GRAPH}/x?p=2") is None
    assert cursors.get("c9999", ("read_channel", TEAM)) == f"{GRAPH}/x?p=1"


async def test_a_needed_sign_in_propagates_from_a_read(graph, monkeypatch):
    # The turn's guard turns it into sign_in_required; the tool must not
    # swallow it as a Graph refusal.
    from agents.oauth2 import OAuthAuthorizationRequired

    t = tools()

    async def ask_sign_in(*_args: Any, **_kwargs: Any) -> Any:
        raise OAuthAuthorizationRequired("connector:microsoft:x")

    monkeypatch.setattr(t.client, "read", ask_sign_in)
    with pytest.raises(OAuthAuthorizationRequired):
        await t.teams_read_channel(TEAM, CHANNEL)
    with pytest.raises(OAuthAuthorizationRequired):
        await t.teams_list_teams()


@pytest.mark.parametrize(("status", "code"), [(403, "forbidden"), (404, "not_found"),
                                              (410, "not_found"), (500, "provider_error")])
async def test_graph_refusals_map_to_fixed_codes(graph, status, code):
    graph.on(messages_path(), status)
    result = await tools().teams_read_channel(TEAM, CHANNEL)
    assert result == tc.error(code)


async def test_a_429_is_retried_then_throttled(graph):
    graph.on(messages_path(), 429)
    result = await tools().teams_read_channel(TEAM, CHANNEL)
    assert error_code(result) == "throttled"
    assert len(graph.sent(messages_path())) == gh.READ_RETRIES + 1
    assert graph.waits == [1, 1, 1]  # type: ignore[attr-defined]


async def test_a_429_then_an_answer_reads_the_page(graph):
    graph.on(messages_path(), 429, {"value": [message()]})
    result = await tools().teams_read_channel(TEAM, CHANNEL)
    assert [m["id"] for m in result["messages"]] == [MSG]


async def test_logs_hold_no_message_text_name_or_url(graph, caplog):
    caplog.set_level(logging.DEBUG)
    graph.on("/me/joinedTeams", {"value": [{"id": TEAM, "displayName": TEAM_NAME}]})
    graph.on(messages_path(), {"value": [message(body={
        "contentType": "html", "content": f"<p>{MESSAGE_TEXT}<p unclosed"})]})
    graph.on(f"/teams/{TEAM}/channels", 403)
    graph.on(f"/chats/{CHAT}/messages", {"value": [message()],
                                         "@odata.nextLink": "https://evil.example.com/z"})
    t = tools(allow_chats=True)
    await t.teams_list_teams()
    await t.teams_read_channel(TEAM, CHANNEL)
    await t.teams_list_channels(TEAM)
    await t.teams_read_chat(CHAT)
    logged = caplog.text
    for marker in (MESSAGE_TEXT, SENDER, TEAM_NAME, "graph.microsoft.com", "evil.example.com",
                   CHANNEL, CHAT):
        assert marker not in logged


# ---------------------------------------------------------------------------
# Chats
# ---------------------------------------------------------------------------
async def test_list_chats_expands_members(graph):
    members = [{"displayName": f"Person {i}"} for i in range(25)]
    graph.on("/me/chats", {"value": [
        {"id": CHAT, "topic": None, "chatType": "group", "members": members,
         "lastUpdatedDateTime": "2026-12-21T08:00:00Z"},
        {"id": "19:x_y@unq.gbl.spaces", "topic": "Plan\u2028ning", "chatType": "oneOnOne",
         "members": [{"displayName": "A"}, {"displayName": None}],
         "lastUpdatedDateTime": "not a time"},
    ]})
    result = await tools(allow_chats=True).teams_list_chats(limit=7)
    (sent,) = graph.sent("/me/chats")
    assert sent.url.params["$expand"] == "members" and sent.url.params["$top"] == "7"
    first, second = result["chats"]
    assert first["id"] == CHAT and first["topic"] == "" and first["chat_type"] == "group"
    assert first["members"] == [f"Person {i}" for i in range(tc.LIST_MEMBERS_MAX)]
    assert first["members_count"] == 25
    assert first["last_updated"] == "2026-12-21T08:00:00Z"
    assert second["topic"] == "Planning" and second["members"] == ["A"]
    assert second["members_count"] == 2 and second["last_updated"] is None
    assert result["next_cursor"] is None


async def test_read_chat_reads_the_chats_messages(graph):
    path = f"/chats/{CHAT}/messages"
    graph.on(path, {"value": [message(), message("9", messageType="unknownFutureValue")]})
    result = await tools(allow_chats=True).teams_read_chat(CHAT, limit=10)
    (sent,) = graph.sent(path)
    assert CHAT_SEGMENT in sent.url.raw_path.decode() and sent.url.params["$top"] == "10"
    assert [m["id"] for m in result["messages"]] == [MSG] and result["skipped"] == 1


@pytest.mark.parametrize("channel_like", ["19:abc@thread.tacv2", "19:abc@THREAD.TACV2"])
async def test_read_chat_refuses_a_channel_id(graph, channel_like):
    # A channel id has the form of a chat id; /chats/{channel id} must not be read.
    result = await tools(allow_chats=True).teams_read_chat(channel_like)
    assert result["error"]["code"] == "invalid_argument"
    assert result["error"]["argument"] == "chat_id"
    assert channel_like not in str(result)
    assert graph.requests == []


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
def _names(toolset: Any) -> set[str]:
    return set(toolset.tools)


def test_the_toolset_registers_by_switch():
    client_ = gh.GraphClient(_StaticAuth())
    assert _names(gt.toolset_for(client_, context())) == {
        tc.LIST_TEAMS, tc.LIST_CHANNELS, tc.READ_CHANNEL, tc.READ_REPLIES}
    assert _names(gt.toolset_for(client_, context(allow_channel_read=False))) == {
        tc.LIST_TEAMS, tc.LIST_CHANNELS}
    assert _names(gt.toolset_for(client_, context(allow_chats=True))) == {
        tc.LIST_TEAMS, tc.LIST_CHANNELS, tc.READ_CHANNEL, tc.READ_REPLIES,
        tc.LIST_CHATS, tc.READ_CHAT}
    # Proposals are another module's (graph_teams_send): never registered here.
    assert not _names(gt.toolset_for(client_, context(
        allow_channel_post=True, allow_chats=True, allow_chat_send=True))) & set(tc.SEND_TOOLS)
    for tool in gt.toolset_for(client_, context(allow_chats=True)).tools.values():
        assert tool.description.endswith(tc.DATA_NOTE)


async def test_without_channel_reads_listing_still_works(graph):
    graph.on("/me/joinedTeams", {"value": [{"id": TEAM, "displayName": "A"}]})
    graph.on(f"/teams/{TEAM}/channels", {"value": [{"id": CHANNEL, "displayName": "G"}]})
    t = tools(allow_channel_read=False)
    assert [x["id"] for x in (await t.teams_list_teams())["teams"]] == [TEAM]
    assert [x["id"] for x in (await t.teams_list_channels(TEAM))["channels"]] == [CHANNEL]


async def test_build_toolset_closes_its_client_with_the_turn():
    ctx = context()
    toolset = gt.build_toolset(ctx)
    assert _names(toolset) == {tc.LIST_TEAMS, tc.LIST_CHANNELS, tc.READ_CHANNEL,
                               tc.READ_REPLIES}
    assert len(ctx.closers) == 1
    await ctx.closers[0]()


def test_the_type_builds_this_module():
    toolset = ctypes.TYPES["teams"].build_toolset(context())
    assert tc.LIST_TEAMS in _names(toolset)


# ---------------------------------------------------------------------------
# A turn: the stored history keeps ids only
# ---------------------------------------------------------------------------
async def test_a_turn_stores_ids_and_the_fixed_line_only(client, monkeypatch, graph):
    entry = {**h.mail_entry(slug="work_teams"), "type": "teams", "name": "Teams",
             "config": {"tenant": h.TENANT, "client_id": h.CLIENT}}
    row = await h.make_connector(entry)
    await h.enable_for(ALICE, row.id)
    async with SessionLocal() as s:
        await upsert_user_token(
            s, user_id=ALICE, server_key=cs.sign_in_key_of(row), access_token="token-alice",
            refresh_token="rt", scope="",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    graph.on(messages_path(), {"value": [message()]})
    script = Script(("work_teams_teams_read_channel",
                     {"team_id": TEAM, "channel_id": CHANNEL, "limit": 5}))
    orchestrator(monkeypatch, script)
    cid, events = await turn(client)
    # The model saw the message in this turn.
    assert MESSAGE_TEXT in json.dumps([str(m) for m in script.messages[1]])
    stored = await stored_model_json(cid)
    assert MESSAGE_TEXT not in stored and SENDER not in stored
    assert '"not_kept":"teams_read_channel: 1 messages"' in stored and MSG in stored
    outputs = [d.get("output") for e, d in events if e == "tool"]
    assert "teams_read_channel: 1 messages" in outputs
