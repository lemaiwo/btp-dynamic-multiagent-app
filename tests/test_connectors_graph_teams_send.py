"""The connector type ``teams``, its POSTING side
(``agents/connectors/graph_teams_send.py``): the three proposal tools that
only store a confirmation card, and the executor that posts once after the
user's click. On an ``httpx.MockTransport`` that stands in for Microsoft Graph
(answers written from the Graph v1.0 reference: shapes only, synthetic values).

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_graph_teams_send.py -q
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.auth import current_principal  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.connectors import graph_teams as gt  # noqa: E402
from agents.connectors import graph_teams_send as gts  # noqa: E402
from agents.connectors import teams_contract as tc  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import (  # noqa: E402
    ChatConfirmation,
    Connector,
    McpOAuthToken,
    SessionLocal,
    upsert_user_token,
)
from tests import connectors_confirm_helpers as h  # noqa: E402

ALICE = h.ALICE
KIND = ctypes.TYPES["teams"]
TEAM = "00000000-0000-0000-0000-0000000000a1"
TEAM2 = "00000000-0000-0000-0000-0000000000a2"
CHANNEL = "19:abc@thread.tacv2"
CHAT = "19:abc@thread.v2"
MSG = "1616991463150"
# What Teams or the model holds: none of it may reach a log line or an error.
TEXT = "Status update for the channel marker-post-6631"
TEAM_NAME = "Team marker-team-7710"
CHANNEL_NAME = "Channel marker-chan-1184"
PARENT_TEXT = "The parent message marker-parent-5093"
SENDER = "Sender marker-name-4402"
GRAPH_TEXT = "graph-internal-detail-91zt"

POST_PATH = f"/teams/{TEAM}/channels/{CHANNEL}/messages"
REPLY_PATH = f"{POST_PATH}/{MSG}/replies"
CHAT_PATH = f"/chats/{CHAT}/messages"
ALL_ON = {"allow_channel_post": True, "allow_chats": True, "allow_chat_send": True}


# ---------------------------------------------------------------------------
# The fake Graph
# ---------------------------------------------------------------------------
class _Raising(httpx.AsyncByteStream):
    """An error body that fails when anybody reads it."""

    async def __aiter__(self):
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover


class FakeGraph:
    """Routes by method and decoded path; each route is a list of answers
    taken in order (the last one repeats). Records every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Any]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, *answers: Any) -> None:
        self.routes[(method, path)] = list(answers)

    def sent(self, method: str, path: str | None = None) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method
                and (path is None or r.url.path == "/v1.0" + path)]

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
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, int) and 200 <= answer < 300:
            return httpx.Response(answer)
        if isinstance(answer, int):
            return httpx.Response(answer, stream=_Raising(),
                                  headers={"retry-after": "1"} if answer == 429 else {})
        status, body = answer
        return httpx.Response(status, json=body)


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(gh, "sleep", no_sleep)
    return fake


@pytest.fixture(autouse=True)
async def _clean():
    await h.fresh_db()
    async with SessionLocal() as s:
        await s.execute(delete(McpOAuthToken))
        await s.commit()
    token = current_principal.set(ALICE)
    yield
    current_principal.reset(token)
    await cf.drain(5)
    await h.wipe()


def teams_entry(slug: str = "work_teams", **config: Any) -> dict[str, Any]:
    cfg = {"tenant": h.TENANT, "client_id": h.CLIENT, **ALL_ON}
    cfg.update(config)
    return {"slug": slug, "type": "teams", "name": "Teams", "description": "",
            "enabled": True, "audience": "everyone", "config": cfg,
            "secret": {"client_secret": h.SECRET}}


async def setup(*, scope: str | None = None, slug: str = "work_teams",
                **config: Any) -> dict[str, Any]:
    """A teams entry enabled by Alice, her token (``scope`` as stored), a
    conversation and a turn's assistant message."""
    row = await h.make_connector(teams_entry(slug, **config))
    await h.enable_for(ALICE, row.id)
    key = KIND.sign_in_key(json.loads(row.config_json))
    async with SessionLocal() as s:
        await upsert_user_token(
            s, user_id=ALICE, server_key=key, access_token="token-alice",
            refresh_token=None, token_type="Bearer", scope=scope,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == key)
                        .values(account_label="alice@example.com"))
        await s.commit()
    cid = await h.make_conversation(ALICE)
    mid = await h.make_message(cid)
    return {"row": row, "key": key, "cid": cid, "mid": mid,
            "config": KIND.check_config(json.loads(row.config_json))}


def turn_context(env: dict[str, Any], cards: list | None = None,
                 config: dict[str, Any] | None = None) -> ct.TurnContext:
    row = env["row"]
    return ct.TurnContext(
        connector_id=row.id, slug=row.slug, name=row.name, type=row.type, kind="personal",
        status="connected", config=config or env["config"], principal=ALICE, owner=ALICE,
        sign_in_key=env["key"], conversation_id=env["cid"], access="basic",
        propose=cf.ProposeContext(principal=ALICE, conversation_id=env["cid"],
                                  message_id=env["mid"],
                                  emit=(cards.append if cards is not None else lambda _c: None)))


def send_tools(env: dict[str, Any], cards: list | None = None,
               config: dict[str, Any] | None = None) -> gts.TeamsSendTools:
    ctx = turn_context(env, cards, config)
    client = gh.GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    ctx.on_close(client.aclose)
    return gts.TeamsSendTools(client, ctx)


def execute_context(env: dict[str, Any], **changes: Any) -> cf.ExecuteContext:
    row = env["row"]
    data = dict(principal=ALICE, conversation_id=env["cid"], confirmation_id="c-1",
                connector_id=row.id, slug=row.slug, type=row.type, config=env["config"],
                owner=ALICE, sign_in_key=env["key"])
    data.update(changes)
    return cf.ExecuteContext(**data)


def code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


async def stored_rows() -> list[ChatConfirmation]:
    async with SessionLocal() as s:
        return list((await s.execute(select(ChatConfirmation))).scalars())


async def stored_args() -> dict[str, Any]:
    (row,) = await stored_rows()
    return json.loads(row.args_json)["args"]


def names_on(graph: FakeGraph, team_name: str = TEAM_NAME,
             channel_name: str = CHANNEL_NAME) -> None:
    graph.on("GET", f"/teams/{TEAM}", (200, {"id": TEAM, "displayName": team_name}))
    graph.on("GET", f"/teams/{TEAM}/channels/{CHANNEL}",
             (200, {"id": CHANNEL, "displayName": channel_name}))


def parent(**extra: Any) -> dict[str, Any]:
    data = {"id": MSG, "messageType": "message", "deletedDateTime": None,
            "createdDateTime": "2026-12-20T09:05:00.123Z",
            "from": {"user": {"id": "u1", "displayName": SENDER}},
            "body": {"contentType": "html",
                     "content": f"<p>{PARENT_TEXT}</p><p>second   line</p>"}}
    data.update(extra)
    return data


def members(count: int, start: int = 0) -> list[dict[str, Any]]:
    return [{"id": f"m{i}", "displayName": f"Person {i}"} for i in range(start, start + count)]


POST_ARGS = {"account": "alice@example.com", "team_id": TEAM, "team_name": "A team",
             "channel_id": CHANNEL, "channel_name": "General", "text": TEXT}
REPLY_ARGS = {**POST_ARGS, "message_id": MSG, "parent_from": "Bob",
              "parent_created": "Sun 20 Dec 2026, 09:05 UTC", "parent_preview": "Hello"}
CHAT_ARGS = {"account": "alice@example.com", "chat_id": CHAT, "chat_topic": "",
             "chat_type": "group", "members": ["Alice", "Bob"], "members_count": 2,
             "text": TEXT}
CASES = {tc.POST: (POST_ARGS, POST_PATH, "posted", "ChannelMessage.Send"),
         tc.REPLY: (REPLY_ARGS, REPLY_PATH, "posted", "ChannelMessage.Send"),
         tc.SEND_CHAT: (CHAT_ARGS, CHAT_PATH, "sent", "ChatMessage.Send")}


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("config,proposals", [
    ({}, set()),
    ({"allow_channel_post": True}, {tc.POST, tc.REPLY}),
    # Without channel reads the parent message cannot be read for the card.
    ({"allow_channel_post": True, "allow_channel_read": False}, {tc.POST}),
    ({"allow_chats": True}, set()),
    ({"allow_chats": True, "allow_chat_send": True}, {tc.SEND_CHAT}),
    (ALL_ON, {tc.POST, tc.REPLY, tc.SEND_CHAT}),
])
async def test_the_proposals_are_registered_by_switch(config, proposals):
    env = await setup(**{"allow_channel_post": False, "allow_chats": False,
                         "allow_chat_send": False})
    cfg = KIND.check_config({"tenant": h.TENANT, "client_id": h.CLIENT, **config})
    ctx = turn_context(env, config=cfg)
    toolset = gt.build_toolset(ctx)
    names = set(toolset.tools)
    assert names & set(tc.SEND_TOOLS) == proposals
    assert names == set(tc.tools_for(cfg))
    for name in proposals:
        description = toolset.tools[name].description
        assert tc.DATA_NOTE in description and tc.SEND_NOTE in description
    for closer in ctx.closers:
        await closer()


def test_the_type_executes_through_this_module():
    assert ctypes._graph_module("graph_teams_send") is gts


# ---------------------------------------------------------------------------
# Proposals: the server completes the card, nothing is posted
# ---------------------------------------------------------------------------
async def test_a_post_stores_the_names_graph_answered(graph):
    env = await setup()
    cards: list = []
    names_on(graph)
    answer = await send_tools(env, cards).teams_post_message(TEAM, CHANNEL, TEXT)
    assert answer["status"] == "awaiting_confirmation"
    assert await stored_args() == {"account": "alice@example.com", "team_id": TEAM,
                                   "team_name": TEAM_NAME, "channel_id": CHANNEL,
                                   "channel_name": CHANNEL_NAME, "text": TEXT}
    (shown,) = cards
    assert shown["title"] == "Post in channel" and shown["body"] == TEXT
    assert shown["fields"] == [{"label": "Team", "value": TEAM_NAME},
                               {"label": "Channel", "value": CHANNEL_NAME}]
    team_read, channel_read = graph.requests
    assert team_read.url.params["$select"] == "displayName"
    assert channel_read.url.params["$select"] == "displayName"
    # The ids go out as one encoded segment each.
    assert "19%3Aabc%40thread.tacv2" in channel_read.url.raw_path.decode()
    assert graph.sent("POST") == []


async def test_names_are_filtered_and_cut_so_the_card_renders(graph):
    env = await setup()
    names_on(graph, team_name="T\u202e" + "x" * 500, channel_name=None)
    answer = await send_tools(env).teams_post_message(TEAM, CHANNEL, TEXT)
    assert answer["status"] == "awaiting_confirmation", answer
    args = await stored_args()
    assert "\u202e" not in args["team_name"] and len(args["team_name"]) <= tc.NAME_MAX
    assert args["team_name"].endswith(tc.CUT_MARK)
    assert args["channel_name"] == ""
    tc.card(tc.POST, args)  # never raises at the click


async def test_a_team_outside_the_pins_is_refused_before_any_call(graph):
    env = await setup(teams=[TEAM2])
    answer = await send_tools(env).teams_post_message(TEAM, CHANNEL, TEXT)
    assert code(answer) == "team_not_allowed"
    answer = await send_tools(env).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    assert code(answer) == "team_not_allowed"
    assert graph.requests == [] and await stored_rows() == []


@pytest.mark.parametrize("call,argument", [
    (lambda t: t.teams_post_message("bad id/x", CHANNEL, TEXT), "team_id"),
    (lambda t: t.teams_post_message(TEAM, "..", TEXT), "channel_id"),
    (lambda t: t.teams_post_message(TEAM, CHANNEL, "   "), "text"),
    (lambda t: t.teams_post_message(TEAM, CHANNEL, "a\r\nb"), "text"),
    (lambda t: t.teams_post_message(TEAM, CHANNEL, "x" * (tc.TEXT_MAX + 1)), "text"),
    (lambda t: t.teams_post_message(TEAM, CHANNEL, 5), "text"),
    (lambda t: t.teams_reply_message(TEAM, CHANNEL, "1 2", TEXT), "message_id"),
    (lambda t: t.teams_send_chat_message("chat?x", TEXT), "chat_id"),
])
async def test_arguments_of_another_form_are_refused_without_a_call(graph, call, argument):
    env = await setup()
    answer = await call(send_tools(env))
    assert answer["error"]["code"] == "invalid_argument"
    assert answer["error"]["argument"] == argument
    assert "bad id" not in json.dumps(answer) and "chat?x" not in json.dumps(answer)
    assert graph.requests == [] and await stored_rows() == []


@pytest.mark.parametrize("status,expected", [(403, "forbidden"), (404, "not_found"),
                                             (500, "provider_error")])
async def test_a_refused_read_stores_nothing(graph, status, expected):
    env = await setup()
    graph.on("GET", f"/teams/{TEAM}", status)
    answer = await send_tools(env).teams_post_message(TEAM, CHANNEL, TEXT)
    assert code(answer) == expected
    assert await stored_rows() == []


async def test_a_reply_stores_the_parent_as_read(graph):
    env = await setup()
    cards: list = []
    names_on(graph)
    graph.on("GET", f"{POST_PATH}/{MSG}", (200, parent()))
    answer = await send_tools(env, cards).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    assert answer["status"] == "awaiting_confirmation", answer
    args = await stored_args()
    assert args["message_id"] == MSG and args["text"] == TEXT
    assert args["team_name"] == TEAM_NAME and args["channel_name"] == CHANNEL_NAME
    assert args["parent_from"] == SENDER
    assert args["parent_created"] == "Sun 20 Dec 2026, 09:05 UTC"
    # One line, the HTML read as text.
    assert args["parent_preview"] == f"{PARENT_TEXT} second line"
    (shown,) = cards
    assert shown["title"] == "Reply in channel"
    assert {"label": "In reply to",
            "value": f"{SENDER}, Sun 20 Dec 2026, 09:05 UTC: {PARENT_TEXT} second line"
            } in shown["fields"]


async def test_a_long_parent_is_cut_to_the_preview(graph):
    env = await setup()
    names_on(graph)
    graph.on("GET", f"{POST_PATH}/{MSG}",
             (200, parent(body={"contentType": "text", "content": "w " * 3000},
                          createdDateTime="not a time", **{"from": None})))
    answer = await send_tools(env).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    assert answer["status"] == "awaiting_confirmation", answer
    args = await stored_args()
    assert len(args["parent_preview"]) <= tc.PARENT_PREVIEW_MAX
    assert args["parent_preview"].endswith(tc.CUT_MARK)
    assert args["parent_from"] == gts.UNKNOWN_SENDER
    assert args["parent_created"] == gts.UNKNOWN_TIME
    tc.card(tc.REPLY, args)


@pytest.mark.parametrize("node", [parent(id="1700000000999"), parent(id=None),
                                  {k: v for k, v in parent().items() if k != "id"}])
async def test_a_parent_answered_for_another_id_is_a_provider_error(graph, node):
    # The card must show the message the reply goes to: a Graph answer for
    # another message (or none) is no parent.
    env = await setup()
    names_on(graph)
    graph.on("GET", f"{POST_PATH}/{MSG}", (200, node))
    answer = await send_tools(env).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    assert answer["error"]["code"] == "provider_error"
    assert await stored_rows() == []


@pytest.mark.parametrize("node", [
    parent(messageType="systemEventMessage"),
    parent(deletedDateTime="2026-12-20T10:00:00Z"),
    {"id": MSG},
])
async def test_a_reply_to_a_system_or_deleted_message_is_refused(graph, node):
    env = await setup()
    names_on(graph)
    graph.on("GET", f"{POST_PATH}/{MSG}", (200, node))
    answer = await send_tools(env).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    assert answer["error"]["code"] == "invalid_argument"
    assert answer["error"]["argument"] == "message_id"
    assert await stored_rows() == []


async def test_a_chat_message_stores_topic_and_members_as_read(graph):
    env = await setup()
    cards: list = []
    link = gh.GRAPH_BASE + f"/chats/{CHAT}/members?$skiptoken=p2"
    graph.on("GET", f"/chats/{CHAT}", (200, {"id": CHAT, "topic": None, "chatType": "group"}))
    graph.on("GET", f"/chats/{CHAT}/members",
             (200, {"value": members(15), "@odata.nextLink": link}),
             (200, {"value": [*members(10, 15), {"id": "m-x", "displayName": None}]}))
    answer = await send_tools(env, cards).teams_send_chat_message(CHAT, TEXT)
    assert answer["status"] == "awaiting_confirmation", answer
    args = await stored_args()
    assert args["chat_id"] == CHAT and args["chat_topic"] == "" and args["chat_type"] == "group"
    assert args["members_count"] == 26
    assert args["members"] == [f"Person {i}" for i in range(tc.CARD_MEMBERS_MAX)]
    assert graph.sent("GET", f"/chats/{CHAT}")[0].url.params["$select"] == "id,topic,chatType"
    assert len(graph.sent("GET", f"/chats/{CHAT}/members")) == 2
    (shown,) = cards
    assert shown["fields"][0] == {"label": "Chat", "value": "Chat with Person 0, Person 1, "
                                                            "Person 2"}
    assert shown["fields"][1]["value"].startswith("26 people: Person 0")


async def test_a_chat_message_to_a_channel_id_is_refused(graph):
    env = await setup()
    answer = await send_tools(env).teams_send_chat_message("19:abc@thread.tacv2", TEXT)
    assert answer["error"]["code"] == "invalid_argument"
    assert answer["error"]["argument"] == "chat_id"
    assert graph.requests == [] and await stored_rows() == []


async def test_execute_a_stored_channel_id_as_chat_sends_nothing(graph):
    env = await setup()
    args = {**CHAT_ARGS, "chat_id": "19:abc@Thread.Tacv2"}
    assert await gts.execute(tc.SEND_CHAT, args, execute_context(env)) == {
        "outcome": "not_allowed"}
    assert graph.requests == []


async def test_a_large_chat_reads_at_most_a_hundred_members(graph):
    env = await setup()
    link = gh.GRAPH_BASE + f"/chats/{CHAT}/members?$skiptoken=next"
    graph.on("GET", f"/chats/{CHAT}", (200, {"id": CHAT, "topic": "Planning",
                                             "chatType": "meeting"}))
    graph.on("GET", f"/chats/{CHAT}/members",
             (200, {"value": members(60), "@odata.nextLink": link}),
             (200, {"value": members(60, 60), "@odata.nextLink": link}))
    answer = await send_tools(env).teams_send_chat_message(CHAT, TEXT)
    assert answer["status"] == "awaiting_confirmation", answer
    args = await stored_args()
    assert args["members_count"] == tc.MEMBERS_CAP and len(args["members"]) == 20
    assert len(graph.sent("GET", f"/chats/{CHAT}/members")) == 2
    assert tc.card(tc.SEND_CHAT, args)["fields"][1]["value"].startswith("100 or more people")


async def test_a_members_link_off_graph_stores_nothing(graph):
    env = await setup()
    graph.on("GET", f"/chats/{CHAT}", (200, {"id": CHAT, "topic": "x", "chatType": "group"}))
    graph.on("GET", f"/chats/{CHAT}/members",
             (200, {"value": members(2), "@odata.nextLink": "https://evil.example.com/x"}))
    answer = await send_tools(env).teams_send_chat_message(CHAT, TEXT)
    assert code(answer) == "provider_error"
    assert await stored_rows() == []


async def test_a_switch_off_in_the_turns_config_is_not_proposed(graph):
    env = await setup()
    cfg = {**env["config"], "allow_chat_send": False}
    answer = await send_tools(env, config=cfg).teams_send_chat_message(CHAT, TEXT)
    assert code(answer) == "forbidden"
    assert graph.requests == [] and await stored_rows() == []


# ---------------------------------------------------------------------------
# The executor: the stored arguments, sent once
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("action", list(CASES))
async def test_execute_posts_the_stored_text_once_as_plain_text(graph, action):
    args, path, outcome, _scope = CASES[action]
    env = await setup()
    graph.on("POST", path, (201, {"id": "1700000000001", "etag": "1"}))
    assert await gts.execute(action, args, execute_context(env)) == {"outcome": outcome}
    (sent,) = graph.requests
    assert sent.method == "POST" and sent.url.path == "/v1.0" + path
    assert json.loads(sent.content) == {"body": {"contentType": "text", "content": TEXT}}
    assert sent.url.query == b""


@pytest.mark.parametrize("answer,outcome", [
    (403, "forbidden"), (404, "not_found"), (410, "not_found"), (429, "throttled"),
    (400, "provider_error"), (500, "outcome_unknown"), (503, "outcome_unknown"),
    (200, "outcome_unknown"), (302, "outcome_unknown"),
    (httpx.ReadTimeout("slow"), "outcome_unknown"),
    (httpx.RemoteProtocolError("gone"), "outcome_unknown"),
    (httpx.ConnectError("no route"), "provider_error"),
])
@pytest.mark.parametrize("action", list(CASES))
async def test_execute_outcomes_are_never_repeated(graph, action, answer, outcome):
    args, path, _ok, _scope = CASES[action]
    env = await setup()
    graph.on("POST", path, answer)
    assert await gts.execute(action, args, execute_context(env)) == {"outcome": outcome}
    assert len(graph.requests) == 1


async def test_execute_a_201_with_an_unreadable_answer_is_unknown(graph):
    env = await setup()
    graph.on("POST", POST_PATH, httpx.Response(201, text="not json"))
    assert await gts.execute(tc.POST, POST_ARGS, execute_context(env)) == {
        "outcome": "outcome_unknown"}
    assert len(graph.requests) == 1


async def test_execute_a_narrowed_pin_at_the_click_sends_nothing(graph):
    env = await setup()
    narrowed = {**env["config"], "teams": [TEAM2]}
    for action in (tc.POST, tc.REPLY):
        assert await gts.execute(action, CASES[action][0],
                                 execute_context(env, config=narrowed)) == {
            "outcome": "not_allowed"}
    # A chat is not pinned.
    graph.on("POST", CHAT_PATH, 201)
    assert await gts.execute(tc.SEND_CHAT, CHAT_ARGS, execute_context(env, config=narrowed)) == {
        "outcome": "sent"}
    assert [r.url.path for r in graph.requests] == ["/v1.0" + CHAT_PATH]


@pytest.mark.parametrize("action,switch", [
    (tc.POST, {"allow_channel_post": False}), (tc.REPLY, {"allow_channel_post": False}),
    (tc.REPLY, {"allow_channel_read": False}),
    (tc.SEND_CHAT, {"allow_chat_send": False}),
    (tc.SEND_CHAT, {"allow_chats": False, "allow_chat_send": False}),
])
async def test_execute_a_switch_turned_off_sends_nothing(graph, action, switch):
    env = await setup()
    config = {**env["config"], **switch}
    assert await gts.execute(action, CASES[action][0], execute_context(env, config=config)) == {
        "outcome": "not_allowed"}
    assert graph.requests == []


@pytest.mark.parametrize("bad", [
    {"text": "a\x07b"}, {"text": ""}, {"team_id": "x/y"}, {"team_name": 5},
    {"text": "x" * (tc.TEXT_MAX + 1)}])
async def test_execute_stored_arguments_off_the_contract_send_nothing(graph, bad):
    env = await setup()
    assert await gts.execute(tc.POST, {**POST_ARGS, **bad}, execute_context(env)) == {
        "outcome": "not_allowed"}
    assert await gts.execute("mail_send", POST_ARGS, execute_context(env)) == {
        "outcome": "not_allowed"}
    assert graph.requests == []


@pytest.mark.parametrize("action", list(CASES))
async def test_execute_without_the_write_scope_is_sign_in_required(graph, action):
    # The stored sign-in was made before posting was switched on: "sign in
    # again", decided before anything is sent.
    args, path, _ok, needed = CASES[action]
    granted = ("offline_access openid profile User.Read Team.ReadBasic.All "
               "Channel.ReadBasic.All ChannelMessage.Read.All Chat.Read")
    env = await setup(scope=granted)
    graph.on("POST", path, 201)
    assert await gts.execute(action, args, execute_context(env)) == {
        "outcome": "sign_in_required"}
    assert graph.requests == []
    # With the scope it needs, it is sent.
    async with SessionLocal() as s:
        await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == env["key"])
                        .values(scope=granted + " " + needed))
        await s.commit()
    assert (await gts.execute(action, args, execute_context(env)))["outcome"] in (
        "posted", "sent")
    assert len(graph.requests) == 1


async def test_execute_uses_the_deciding_owner_only(graph):
    env = await setup()
    graph.on("POST", POST_PATH, 201)
    assert await gts.execute(tc.POST, POST_ARGS, execute_context(env, owner=None)) == {
        "outcome": "sign_in_required"}
    assert await gts.execute(tc.POST, POST_ARGS, execute_context(env, owner=h.BOB)) == {
        "outcome": "sign_in_required"}
    assert graph.requests == []


# ---------------------------------------------------------------------------
# Through the confirmation mechanism
# ---------------------------------------------------------------------------
async def _decide(env: dict[str, Any], confirmation_id: str) -> dict[str, Any]:
    async with SessionLocal() as db:
        row = (await db.execute(select(ChatConfirmation)
                                .where(ChatConfirmation.id == confirmation_id))).scalar_one()
        digest = row.digest
    async with SessionLocal() as db:
        return await cf.decide(db, principal=ALICE, conversation_id=env["cid"],
                               confirmation_id=confirmation_id, decision="confirm",
                               digest=digest, advanced=False)


async def test_two_concurrent_clicks_post_once(graph):
    env = await setup()
    names_on(graph)
    proposed = await send_tools(env).teams_post_message(TEAM, CHANNEL, TEXT)
    graph.on("POST", POST_PATH, (201, {"id": "1700000000001"}))
    results = await asyncio.gather(_decide(env, proposed["confirmation_id"]),
                                   _decide(env, proposed["confirmation_id"]),
                                   return_exceptions=True)
    done = [r for r in results if isinstance(r, dict)]
    refused = [r for r in results if isinstance(r, cf.ConfirmationRefused)]
    assert len(done) == 1 and len(refused) == 1 and refused[0].status == 409
    assert done[0]["status"] == "done" and done[0]["outcome"]["code"] == "posted"
    (sent,) = graph.sent("POST")
    # The stored text and the names the card showed: what was confirmed.
    assert json.loads(sent.content) == {"body": {"contentType": "text", "content": TEXT}}


async def test_a_chat_message_click_sends_once(graph):
    env = await setup()
    graph.on("GET", f"/chats/{CHAT}", (200, {"id": CHAT, "topic": "Plan", "chatType": "group"}))
    graph.on("GET", f"/chats/{CHAT}/members", (200, {"value": members(3)}))
    proposed = await send_tools(env).teams_send_chat_message(CHAT, TEXT)
    graph.on("POST", CHAT_PATH, 201)
    done = await _decide(env, proposed["confirmation_id"])
    assert done["status"] == "done" and done["outcome"]["code"] == "sent"
    assert len(graph.sent("POST", CHAT_PATH)) == 1
    with pytest.raises(cf.ConfirmationRefused):
        await _decide(env, proposed["confirmation_id"])
    assert len(graph.sent("POST")) == 1


async def test_a_stored_reply_card_is_not_allowed_once_channel_reads_are_off(graph):
    env = await setup()
    names_on(graph)
    graph.on("GET", f"{POST_PATH}/{MSG}", (200, parent()))
    proposed = await send_tools(env).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    assert proposed["status"] == "awaiting_confirmation", proposed
    async with SessionLocal() as s:
        config = {**env["config"], "allow_channel_read": False}
        await s.execute(update(Connector).where(Connector.id == env["row"].id)
                        .values(config_json=json.dumps(config)))
        await s.commit()
    graph.on("POST", REPLY_PATH, 201)
    with pytest.raises(cf.ConfirmationRefused) as refused:
        await _decide(env, proposed["confirmation_id"])
    assert refused.value.status == 409
    (row,) = await stored_rows()
    assert row.status == "failed" and row.outcome_code == "not_allowed"
    assert graph.sent("POST") == []


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------
async def test_logs_hold_no_text_name_id_or_url(graph, caplog):
    caplog.set_level(logging.DEBUG)
    env = await setup()
    names_on(graph)
    graph.on("GET", f"{POST_PATH}/{MSG}", httpx.Response(500, text=GRAPH_TEXT), (200, parent()))
    await send_tools(env).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    await send_tools(env).teams_reply_message(TEAM, CHANNEL, MSG, TEXT)
    graph.on("POST", REPLY_PATH, httpx.Response(503, text=GRAPH_TEXT))
    assert await gts.execute(tc.REPLY, REPLY_ARGS, execute_context(env)) == {
        "outcome": "outcome_unknown"}
    graph.on("POST", CHAT_PATH, httpx.ReadTimeout("slow"))
    assert await gts.execute(tc.SEND_CHAT, CHAT_ARGS, execute_context(env)) == {
        "outcome": "outcome_unknown"}
    text = "\n".join(r.getMessage() for r in caplog.records
                     if not r.name.startswith(("aiosqlite", "sqlalchemy")))
    for secret in (GRAPH_TEXT, TEXT, TEAM_NAME, CHANNEL_NAME, PARENT_TEXT, SENDER, TEAM,
                   CHANNEL, CHAT, MSG, "thread.tacv2", "graph.microsoft.com", "token-alice"):
        assert secret not in text
