"""The connector type ``outlook_mail`` (``agents/connectors/graph_mail.py``)
and its Graph client (``agents/connectors/graph_http.py``), on an
``httpx.MockTransport`` that stands in for Microsoft Graph.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_graph_mail.py -q
"""

from __future__ import annotations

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
from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.connectors import graph_mail as gm  # noqa: E402
from agents.connectors import mail_contract as mc  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import (  # noqa: E402
    ChatConfirmation,
    McpOAuthToken,
    SessionLocal,
    upsert_user_token,
)
from agents.oauth2 import PerUserOAuth2Auth  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402

ALICE = h.ALICE
KIND = ctypes.TYPES["outlook_mail"]
# Text a mailbox or Graph holds: it must never reach a log line or an error.
GRAPH_TEXT = "graph-internal-detail-73kq"
SUBJECT = "Quarter plans marker-subj-5521"
BODY = "Hello Bob,\nthe plans. marker-body-8830"
ME = {"mail": "alice@example.com", "userPrincipalName": "alice@example.com"}


# ---------------------------------------------------------------------------
# The fake Graph
# ---------------------------------------------------------------------------
class _Raising(httpx.AsyncByteStream):
    """An error body that fails when anybody reads it."""

    async def __aiter__(self):
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover


def message(mid: str = "AAMk-msg1=", **extra: Any) -> dict[str, Any]:
    data = {
        "id": mid, "subject": SUBJECT,
        "from": {"emailAddress": {"name": "Bob", "address": "bob@example.com"}},
        "replyTo": [],
        "toRecipients": [{"emailAddress": {"name": "Alice", "address": "alice@example.com"}},
                         {"emailAddress": {"name": "Carol", "address": "carol@example.com"}}],
        "ccRecipients": [{"emailAddress": {"name": "Dan", "address": "dan@example.org"}}],
        "receivedDateTime": "2026-12-20T09:00:00Z",
        "bodyPreview": "the plans", "isRead": False, "hasAttachments": False,
        "body": {"contentType": "text", "content": BODY},
    }
    data.update(extra)
    return data


def draft(**extra: Any) -> dict[str, Any]:
    data = {
        "id": "AAMk-draft1=", "isDraft": True, "subject": "Agenda",
        "toRecipients": [{"emailAddress": {"address": "bob@example.com"}}],
        "ccRecipients": [], "bccRecipients": [{"emailAddress": {"address": "eve@example.org"}}],
        "body": {"contentType": "text", "content": "Line one\r\nLine two"},
        "hasAttachments": False, "changeKey": "CQAAABYAAAA1",
    }
    data.update(extra)
    return data


class FakeGraph:
    """Routes by method and path; each route is a list of answers taken in
    order (the last one repeats). Records every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Any]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, *answers: Any) -> None:
        self.routes[(method, path)] = list(answers)

    def sent(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests
                if r.method == method and r.url.path == "/v1.0" + path]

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
        if isinstance(answer, int) and 200 <= answer < 300:
            return httpx.Response(answer)
        if isinstance(answer, int):
            return httpx.Response(answer, stream=_Raising(),
                                  headers={"retry-after": "1"} if answer == 429 else {})
        if isinstance(answer, httpx.Response):
            return answer
        status, body = answer
        return httpx.Response(status, json=body)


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


async def setup(*, signed_in: bool = True, slug: str = "work_mail",
                **config: Any) -> dict[str, Any]:
    """An outlook_mail entry enabled by Alice, her token, a conversation and
    a turn's assistant message."""
    row = await h.make_connector(h.mail_entry(slug, **config))
    await h.enable_for(ALICE, row.id)
    key = KIND.sign_in_key(json.loads(row.config_json))
    if signed_in:
        async with SessionLocal() as s:
            await upsert_user_token(
                s, user_id=ALICE, server_key=key, access_token="token-alice",
                refresh_token=None, token_type="Bearer", scope=None,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
            await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == key)
                            .values(account_label="alice@example.com"))
            await s.commit()
    cid = await h.make_conversation(ALICE)
    mid = await h.make_message(cid)
    return {"row": row, "key": key, "cid": cid, "mid": mid,
            "config": KIND.check_config(json.loads(row.config_json))}


def turn_context(env: dict[str, Any], cards: list | None = None) -> ct.TurnContext:
    row = env["row"]
    return ct.TurnContext(
        connector_id=row.id, slug=row.slug, name=row.name, type=row.type, kind="personal",
        status="connected", config=env["config"], principal=ALICE, owner=ALICE,
        sign_in_key=env["key"], conversation_id=env["cid"], access="basic",
        propose=cf.ProposeContext(principal=ALICE, conversation_id=env["cid"],
                                  message_id=env["mid"],
                                  emit=(cards.append if cards is not None else lambda _c: None)))


async def tools_for(env: dict[str, Any], cards: list | None = None) -> tuple[gm.MailTools, Any]:
    ctx = turn_context(env, cards)
    client = gh.GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    ctx.on_close(client.aclose)
    return gm.MailTools(client, ctx), ctx


def execute_context(env: dict[str, Any]) -> cf.ExecuteContext:
    row = env["row"]
    return cf.ExecuteContext(principal=ALICE, conversation_id=env["cid"],
                             confirmation_id="c-1", connector_id=row.id, slug=row.slug,
                             type=row.type, config=env["config"], owner=ALICE,
                             sign_in_key=env["key"])


def code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


async def stored_rows() -> list[ChatConfirmation]:
    async with SessionLocal() as s:
        return list((await s.execute(select(ChatConfirmation))).scalars())


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
async def test_send_tools_exist_only_with_allow_send(graph):
    env = await setup(allow_send=False)
    ctx = turn_context(env)
    names = set(gm.build_toolset(ctx).tools)
    assert names == set(mc.READ_TOOLS)
    env2 = await setup(allow_send=True, slug="other_mail")
    assert set(gm.build_toolset(turn_context(env2)).tools) == set(mc.READ_TOOLS + mc.SEND_TOOLS)
    for closer in ctx.closers:
        await closer()


async def test_descriptions_say_mail_text_is_data(graph):
    env = await setup()
    toolset = gm.build_toolset(turn_context(env))
    for name, tool in toolset.tools.items():
        assert mc.DATA_NOTE in tool.description
        assert (mc.SEND_NOTE in tool.description) == (name in mc.SEND_TOOLS)


async def test_type_registers_contract():
    assert KIND.activity == mc.ACTIVITY
    for activity in mc.ACTIVITY:
        assert ca._REGISTRY[activity.tool] is activity


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
async def test_search_answers_filtered_fields(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    long_subject = "Re: " + "x" * 400 + "\u202e\x07"
    graph.on("GET", "/me/mailFolders/inbox/messages",
             (200, {"value": [message(subject=long_subject), message("AAMk-2"),
                              {"id": "bad id with spaces"}]}))
    answer = await tools.mail_search(limit=1)
    assert answer["more"] is True
    assert [m["id"] for m in answer["messages"]] == ["AAMk-msg1="]
    shown = answer["messages"][0]
    assert "\u202e" not in shown["subject"] and "\x07" not in shown["subject"]
    assert shown["from"] == {"name": "Bob", "address": "bob@example.com"}
    request = graph.requests[0]
    assert request.url.params["$top"] == "2"
    assert request.url.params["$filter"].startswith("receivedDateTime ge ")
    assert "$search" not in request.url.params


async def test_search_with_query_folder_and_unread(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    graph.on("GET", "/me/mailFolders/sentitems/messages",
             (200, {"value": [message(receivedDateTime=recent),
                              message("AAMk-old", receivedDateTime="2000-01-01T00:00:00Z"),
                              message("AAMk-read", receivedDateTime=recent, isRead=True)]}))
    answer = await tools.mail_search(query='plans "Q4"', folder="sent", unread_only=True)
    assert [m["id"] for m in answer["messages"]] == ["AAMk-msg1="]
    assert graph.requests[0].url.params["$search"] == '"plans  Q4 "'


@pytest.mark.parametrize("kwargs,argument", [
    ({"folder": "junk"}, "folder"), ({"limit": 0}, "limit"), ({"limit": 26}, "limit"),
    ({"days": 366}, "days"), ({"query": "x" * 201}, "query"), ({"query": "a\nb"}, "query"),
    ({"unread_only": "yes"}, "unread_only"),
])
async def test_search_refuses_arguments(graph, kwargs, argument):
    env = await setup()
    tools, _ctx = await tools_for(env)
    answer = await tools.mail_search(**kwargs)
    assert code(answer) == "invalid_argument" and answer["error"]["argument"] == argument
    assert graph.requests == []


async def test_read_parts_and_attachments(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    long_body = "a" * 25_000
    graph.on("GET", "/me/messages/AAMk-msg1=",
             (200, message(hasAttachments=True,
                           body={"contentType": "text", "content": long_body})))
    graph.on("GET", "/me/messages/AAMk-msg1=/attachments",
             (200, {"value": [{"name": "plan.pdf", "size": 1200}]}))
    first = await tools.mail_read("AAMk-msg1=")
    assert first["body_chars"] == 25_000 and len(first["body"]) == 20_000
    assert first["next_start"] == 20_000
    assert first["attachments"] == [{"name": "plan.pdf", "size": 1200}]
    assert graph.requests[0].headers["prefer"] == 'outlook.body-content-type="text"'
    second = await tools.mail_read("AAMk-msg1=", start=20_000)
    assert len(second["body"]) == 5_000 and second["next_start"] is None
    beyond = await tools.mail_read("AAMk-msg1=", start=30_000)
    assert code(beyond) == "invalid_argument"


async def test_id_is_one_encoded_segment(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AA+b/c=", (200, message("AA+b/c=")))
    await tools.mail_read("AA+b/c=")
    raw = graph.requests[0].url.raw_path.decode()
    assert raw.startswith("/v1.0/me/messages/AA%2Bb%2Fc%3D")


@pytest.mark.parametrize("bad", ["../me", "a b", "x?y", "", "a" * 513, "a%2F"])
async def test_bad_ids_are_refused_before_sending(graph, bad):
    env = await setup()
    tools, _ctx = await tools_for(env)
    answer = await tools.mail_read(bad)
    assert code(answer) == "invalid_argument"
    assert bad not in json.dumps(answer) or bad == ""
    assert graph.requests == []


@pytest.mark.parametrize("answer,expected", [
    (404, "not_found"), (403, "forbidden"), (500, "provider_error"), (400, "provider_error"),
    (302, "provider_error"), (httpx.ConnectError("x"), "unreachable"),
    (httpx.ReadTimeout("x"), "unreachable"),
])
async def test_read_refusals(graph, answer, expected):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-1", answer)
    result = await tools.mail_read("AAMk-1")
    assert result == mc.error(expected)
    assert len(graph.requests) == 1  # no redirect followed, nothing repeated


async def test_read_retries_429_after_retry_after(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-1", 429, 429, (200, message("AAMk-1")))
    result = await tools.mail_read("AAMk-1")
    assert result["id"] == "AAMk-1"
    assert graph.waits == [1, 1]


async def test_read_gives_up_after_three_retries(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-1", 429)
    assert code(await tools.mail_read("AAMk-1")) == "throttled"
    assert len(graph.requests) == 4


async def test_long_retry_after_is_throttled_at_once(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-1",
             httpx.Response(429, headers={"retry-after": "120"}, stream=_Raising()))
    assert code(await tools.mail_read("AAMk-1")) == "throttled"
    assert len(graph.requests) == 1


async def test_answer_over_4_mb_is_result_too_large(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-1",
             httpx.Response(200, content=b'{"x": "' + b"a" * (4 * 1024 * 1024) + b'"}'))
    assert code(await tools.mail_read("AAMk-1")) == "result_too_large"


async def test_result_over_60000_chars_is_refused(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    many = [{"emailAddress": {"name": "n" * 100, "address": f"u{i}@example.com"}}
            for i in range(600)]
    graph.on("GET", "/me/messages/AAMk-1", (200, message("AAMk-1", toRecipients=many)))
    assert code(await tools.mail_read("AAMk-1")) == "result_too_large"


async def test_no_token_raises_sign_in(graph):
    env = await setup(signed_in=False)
    tools, _ctx = await tools_for(env)
    with pytest.raises(gm.OAuthAuthorizationRequired):
        await tools.mail_read("AAMk-1")
    assert graph.requests == []


async def test_another_principal_never_uses_the_owner_token(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    other = current_principal.set(h.BOB)
    try:
        with pytest.raises(gm.OAuthAuthorizationRequired):
            await tools.mail_read("AAMk-1")
    finally:
        current_principal.reset(other)
    assert graph.requests == []


# ---------------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------------
async def test_create_draft(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("POST", "/me/messages", (201, {
        "id": "AAMk-d1", "webLink": "https://outlook.office365.com/owa/?ItemID=x"}))
    answer = await tools.mail_create_draft(["bob@example.com"], SUBJECT, BODY,
                                           cc=["carol@example.com"])
    assert answer == {"draft_id": "AAMk-d1",
                      "web_link": "https://outlook.office365.com/owa/?ItemID=x"}
    sent = json.loads(graph.requests[0].content)
    assert sent["body"] == {"contentType": "Text", "content": BODY}
    assert sent["ccRecipients"] == [{"emailAddress": {"address": "carol@example.com"}}]


async def test_create_draft_drops_foreign_web_link_and_unknown_outcome(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("POST", "/me/messages", (201, {"id": "AAMk-d1", "webLink": "https://evil.example/x"}),
             500)
    assert await tools.mail_create_draft(["bob@example.com"], "s", "b") == {"draft_id": "AAMk-d1"}
    assert code(await tools.mail_create_draft(["bob@example.com"], "s", "b")) == "outcome_unknown"
    assert len(graph.requests) == 2


async def test_reply_draft_uses_comment_html(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("POST", "/me/messages/AAMk-1/createReplyAll", (201, {"id": "AAMk-d2"}))
    answer = await tools.mail_create_reply_draft("AAMk-1", "a < b\n\nnext", reply_all=True)
    assert answer == {"draft_id": "AAMk-d2"}
    assert json.loads(graph.requests[0].content) == {"comment": "<p>a &lt; b</p><p>next</p>"}


@pytest.mark.parametrize("kwargs,argument", [
    ({"to": ["not-an-address"]}, "to"), ({"to": []}, "to"),
    ({"to": ["bob@example.com"], "cc": ["x@@y"]}, "cc"),
    ({"to": [f"u{i}@example.com" for i in range(21)]}, "to"),
    ({"to": ["bob@example.com"], "subject": "a\x07"}, "subject"),
    ({"to": ["bob@example.com"], "subject": "s" * 256}, "subject"),
    ({"to": ["bob@example.com"], "body": "x" * 20_001}, "body"),
    ({"to": ["bob@example.com"], "body": "\x00"}, "body"),
])
async def test_send_refuses_arguments(graph, kwargs, argument):
    env = await setup()
    tools, _ctx = await tools_for(env)
    args = {"subject": SUBJECT, "body": BODY, **kwargs}
    answer = await tools.mail_send(**args)
    assert code(answer) == "invalid_argument" and answer["error"]["argument"] == argument
    assert await stored_rows() == []


# ---------------------------------------------------------------------------
# Proposals (nothing leaves in the turn)
# ---------------------------------------------------------------------------
async def test_send_proposes_and_sends_nothing(graph):
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools, _ctx = await tools_for(env, cards)
    answer = await tools.mail_send(["bob@example.com", "BOB@example.com"], SUBJECT, BODY,
                                   cc=["carol@example.com"])
    assert answer["status"] == "awaiting_confirmation"
    assert graph.requests == []
    (row,) = await stored_rows()
    assert json.loads(row.args_json)["args"] == {
        "account": "alice@example.com", "to": ["bob@example.com"],
        "cc": ["carol@example.com"], "subject": SUBJECT, "body": BODY}
    (card,) = cards
    assert card["title"] == "Send mail" and card["account"] == "alice@example.com"
    assert card["fields"] == [{"label": "To", "value": ["bob@example.com"]},
                              {"label": "Cc", "value": ["carol@example.com"]},
                              {"label": "Subject", "value": SUBJECT}]
    assert card["body"] == BODY


async def test_recipient_domains_at_proposal(graph):
    env = await setup(recipient_domains=["example.com"])
    tools, _ctx = await tools_for(env)
    answer = await tools.mail_send(["bob@example.com"], SUBJECT, BODY, cc=["dan@example.org"])
    assert code(answer) == "recipient_not_allowed"
    sub = await tools.mail_send(["bob@sub.example.com"], SUBJECT, BODY)
    assert code(sub) == "recipient_not_allowed"
    ok = await tools.mail_send(["Bob@Example.COM"], SUBJECT, BODY)
    assert ok["status"] == "awaiting_confirmation"


async def test_reply_card_names_the_recipients_the_server_read(graph):
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools, _ctx = await tools_for(env, cards)
    graph.on("GET", "/me/messages/AAMk-msg1=", (200, message()))
    graph.on("GET", "/me", (200, ME))
    answer = await tools.mail_send_reply("AAMk-msg1=", "Thanks", reply_all=True)
    assert answer["status"] == "awaiting_confirmation"
    args = json.loads((await stored_rows())[0].args_json)["args"]
    # Bob (sender) and Carol (To); Alice herself (her mailbox as /me names
    # it) left out; Dan as Cc.
    assert args["to"] == ["bob@example.com", "carol@example.com"]
    assert args["cc"] == ["dan@example.org"]
    assert args["subject"] == SUBJECT and args["reply_all"] is True
    assert cards[0]["fields"] == [
        {"label": "To", "value": ["bob@example.com", "carol@example.com"]},
        {"label": "Cc", "value": ["dan@example.org"]},
        {"label": "In reply to", "value": SUBJECT}]
    assert [r.method for r in graph.requests] == ["GET", "GET"]


async def test_reply_leaves_out_the_mailbox_graph_names_not_the_label(graph):
    # The sign-in label is a display name here: the own address comes from
    # /me (mail and userPrincipalName), read once per turn.
    env = await setup()
    async with SessionLocal() as s:
        await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == env["key"])
                        .values(account_label="Alice Example"))
        await s.commit()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-msg1=", (200, message(toRecipients=[
        {"emailAddress": {"address": "ALICE@example.com"}},
        {"emailAddress": {"address": "a.example@example.com"}},
        {"emailAddress": {"address": "carol@example.com"}}])))
    graph.on("GET", "/me", (200, {"mail": "alice@example.com",
                                  "userPrincipalName": "a.example@example.com"}))
    await tools.mail_send_reply("AAMk-msg1=", "Thanks", reply_all=True)
    await tools.mail_send_reply("AAMk-msg1=", "Again", reply_all=True)
    rows = await stored_rows()
    for row in rows:
        assert json.loads(row.args_json)["args"]["to"] == ["bob@example.com",
                                                           "carol@example.com"]
    assert len(graph.sent("GET", "/me")) == 1


@pytest.mark.parametrize("me", [404, 500, (200, {"mail": None, "userPrincipalName": "x"})])
async def test_reply_without_own_address_removes_nobody(graph, me):
    # /me unreadable or without an address: nobody is left out, so a real
    # recipient is never removed (the user sees herself on the card).
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-msg1=", (200, message()))
    graph.on("GET", "/me", me)
    answer = await tools.mail_send_reply("AAMk-msg1=", "Thanks", reply_all=True)
    assert answer["status"] == "awaiting_confirmation"
    args = json.loads((await stored_rows())[0].args_json)["args"]
    assert args["to"] == ["bob@example.com", "alice@example.com", "carol@example.com"]


async def test_reply_goes_to_reply_to_and_respects_domains(graph):
    env = await setup(recipient_domains=["example.com"])
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-msg1=", (200, message(
        replyTo=[{"emailAddress": {"address": "list@example.com"}}])))
    answer = await tools.mail_send_reply("AAMk-msg1=", "Thanks")
    assert answer["status"] == "awaiting_confirmation"
    args = json.loads((await stored_rows())[0].args_json)["args"]
    assert args["to"] == ["list@example.com"] and args["cc"] == []
    refused = await tools.mail_send_reply("AAMk-msg1=", "Thanks", reply_all=True)
    assert code(refused) == "recipient_not_allowed"  # dan@example.org


async def test_send_draft_reads_the_draft(graph):
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools, _ctx = await tools_for(env, cards)
    graph.on("GET", "/me/messages/AAMk-draft1=", (200, draft()))
    answer = await tools.mail_send_draft("AAMk-draft1=")
    assert answer["status"] == "awaiting_confirmation"
    args = json.loads((await stored_rows())[0].args_json)["args"]
    assert args["to"] == ["bob@example.com"] and args["bcc"] == ["eve@example.org"]
    assert args["body"] == "Line one\nLine two"
    assert args["body_digest"] == mc.body_digest("Line one\r\nLine two")
    assert args["change_key"] == "CQAAABYAAAA1" and "formatted" not in args
    assert cards[0]["fields"] == [{"label": "To", "value": ["bob@example.com"]},
                                  {"label": "Bcc", "value": ["eve@example.org"]},
                                  {"label": "Subject", "value": "Agenda"}]


async def test_send_draft_with_formatting_says_so_on_the_card(graph):
    # The first read is the text rendering (Prefer text), the second the
    # draft's own form: HTML, so the card says it shows the text only.
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools, _ctx = await tools_for(env, cards)
    graph.on("GET", "/me/messages/AAMk-draft1=", (200, draft()), (200, draft(body={
        "contentType": "html", "content": "<p>Line one</p><a href='https://example.org'>x</a>"})))
    answer = await tools.mail_send_draft("AAMk-draft1=")
    assert answer["status"] == "awaiting_confirmation"
    args = json.loads((await stored_rows())[0].args_json)["args"]
    assert args[mc.FORMATTED_KEY] is True
    assert cards[0]["fields"][-1] == {
        "label": "Formatting", "value": "This draft has formatting. The card shows its text only."}
    reads = graph.sent("GET", "/me/messages/AAMk-draft1=")
    assert reads[0].headers.get("prefer") == 'outlook.body-content-type="text"'
    assert "prefer" not in reads[1].headers


@pytest.mark.parametrize("extra", [{"isDraft": False}, {"hasAttachments": True},
                                   {"toRecipients": [], "bccRecipients": []},
                                   {"subject": "a\x07b"}, {"changeKey": None},
                                   {"changeKey": "a b"}])
async def test_send_draft_refusals(graph, extra):
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-draft1=", (200, draft(**extra)))
    assert code(await tools.mail_send_draft("AAMk-draft1=")) == "invalid_argument"
    assert await stored_rows() == []


async def test_confirmation_limit_per_turn(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    for _ in range(cf.MAX_PER_TURN):
        assert (await tools.mail_send(["bob@example.com"], "s", "b"))["status"] == (
            "awaiting_confirmation")
    assert code(await tools.mail_send(["bob@example.com"], "s", "b")) == "confirmation_limit"


# ---------------------------------------------------------------------------
# The executor (the click)
# ---------------------------------------------------------------------------
SEND_ARGS = {"account": "alice@example.com", "to": ["bob@example.com"],
             "cc": ["carol@example.com"], "subject": SUBJECT, "body": BODY}


async def test_execute_sends_the_stored_mail_once(graph):
    env = await setup()
    graph.on("POST", "/me/sendMail", 202)
    answer = await gm.execute("mail_send", SEND_ARGS, execute_context(env))
    assert answer == {"outcome": "sent"}
    (request,) = graph.requests
    assert json.loads(request.content) == {"message": {
        "subject": SUBJECT, "body": {"contentType": "Text", "content": BODY},
        "toRecipients": [{"emailAddress": {"address": "bob@example.com"}}],
        "ccRecipients": [{"emailAddress": {"address": "carol@example.com"}}]},
        "saveToSentItems": True}


@pytest.mark.parametrize("answer,outcome", [
    (500, "outcome_unknown"), (503, "outcome_unknown"), (302, "outcome_unknown"),
    (200, "outcome_unknown"), (httpx.ReadTimeout("x"), "outcome_unknown"),
    (httpx.RemoteProtocolError("x"), "outcome_unknown"),
    (httpx.ConnectError("x"), "provider_error"), (429, "throttled"), (403, "forbidden"),
    (404, "not_found"), (400, "provider_error"),
])
async def test_execute_outcomes_never_repeat(graph, answer, outcome):
    env = await setup()
    graph.on("POST", "/me/sendMail", answer)
    assert await gm.execute("mail_send", SEND_ARGS, execute_context(env)) == {"outcome": outcome}
    assert len(graph.requests) == 1


async def test_execute_without_token_is_sign_in_required(graph):
    env = await setup(signed_in=False)
    result = await gm.execute("mail_send", SEND_ARGS, execute_context(env))
    assert result == {"outcome": "sign_in_required"}
    assert graph.requests == []


async def test_execute_rechecks_domains_before_the_call(graph):
    env = await setup()
    ctx = execute_context(env)
    narrowed = cf.ExecuteContext(**{**ctx.__dict__,
                                    "config": {**ctx.config, "recipient_domains": ["example.org"]}})
    assert await gm.execute("mail_send", SEND_ARGS, narrowed) == {
        "outcome": "recipient_not_allowed"}
    no_send = cf.ExecuteContext(**{**ctx.__dict__,
                                   "config": {**ctx.config, "allow_send": False}})
    assert await gm.execute("mail_send", SEND_ARGS, no_send) == {"outcome": "not_allowed"}
    assert graph.requests == []


async def test_execute_reply_sends_stored_recipients(graph):
    env = await setup()
    graph.on("POST", "/me/messages/AAMk-msg1=/reply", 202)
    args = {"account": "alice@example.com", "message_id": "AAMk-msg1=", "reply_all": True,
            "to": ["bob@example.com"], "cc": ["dan@example.org"], "subject": SUBJECT,
            "body": "Thanks\nAlice"}
    assert await gm.execute("mail_send_reply", args, execute_context(env)) == {"outcome": "sent"}
    sent = json.loads(graph.requests[0].content)
    assert sent == {"comment": "<p>Thanks<br>Alice</p>", "message": {
        "toRecipients": [{"emailAddress": {"address": "bob@example.com"}}],
        "ccRecipients": [{"emailAddress": {"address": "dan@example.org"}}]}}


async def _draft_args() -> dict[str, Any]:
    read = gm.read_draft(draft())
    return {"account": "alice@example.com", "draft_id": "AAMk-draft1=", **read}


async def test_execute_draft_unchanged_is_sent(graph):
    env = await setup()
    graph.on("GET", "/me/messages/AAMk-draft1=", (200, draft()))
    graph.on("POST", "/me/messages/AAMk-draft1=/send", 202)
    assert await gm.execute("mail_send_draft", await _draft_args(),
                            execute_context(env)) == {"outcome": "sent"}
    assert len(graph.sent("POST", "/me/messages/AAMk-draft1=/send")) == 1


@pytest.mark.parametrize("extra", [
    {"body": {"content": "Line one\r\nLine 2"}}, {"subject": "Agenda!"},
    {"bccRecipients": []}, {"hasAttachments": True}, {"isDraft": False},
    {"ccRecipients": [{"emailAddress": {"address": "x@example.com"}}]},
    # Only the HTML changed: the text and its digest are the same, the
    # changeKey is not.
    {"changeKey": "CQAAABYAAAA2"}, {"changeKey": None},
])
async def test_execute_changed_draft_is_not_sent(graph, extra):
    env = await setup()
    graph.on("GET", "/me/messages/AAMk-draft1=", (200, draft(**extra)))
    graph.on("POST", "/me/messages/AAMk-draft1=/send", 202)
    assert await gm.execute("mail_send_draft", await _draft_args(),
                            execute_context(env)) == {"outcome": "draft_changed"}
    assert graph.sent("POST", "/me/messages/AAMk-draft1=/send") == []


async def test_execute_draft_gone_is_not_found(graph):
    env = await setup()
    graph.on("GET", "/me/messages/AAMk-draft1=", 404)
    assert await gm.execute("mail_send_draft", await _draft_args(),
                            execute_context(env)) == {"outcome": "not_found"}


# Every write of an executor: the same failure table (sent once, never
# repeated; may have left = outcome_unknown; refused or never left = a failure).
FAILURES = [
    (500, "outcome_unknown"), (503, "outcome_unknown"), (302, "outcome_unknown"),
    (200, "outcome_unknown"), (201, "outcome_unknown"),
    (httpx.Response(202, content=b"not json"), "outcome_unknown"),
    (httpx.ReadTimeout("x"), "outcome_unknown"), (httpx.WriteTimeout("x"), "outcome_unknown"),
    (httpx.RemoteProtocolError("x"), "outcome_unknown"),
    (httpx.ConnectError("x"), "provider_error"), (httpx.ConnectTimeout("x"), "provider_error"),
    (429, "throttled"), (403, "forbidden"), (404, "not_found"), (400, "provider_error"),
]
REPLY_ARGS = {"account": "alice@example.com", "message_id": "AAMk-msg1=", "reply_all": False,
              "to": ["bob@example.com"], "cc": [], "subject": SUBJECT, "body": "Thanks"}


@pytest.mark.parametrize("reply_all", [False, True])
@pytest.mark.parametrize("answer,outcome", FAILURES)
async def test_execute_reply_outcomes_never_repeat(graph, answer, outcome, reply_all):
    env = await setup()
    graph.on("POST", "/me/messages/AAMk-msg1=/reply", answer)
    args = {**REPLY_ARGS, "reply_all": reply_all,
            "cc": ["dan@example.org"] if reply_all else []}
    assert await gm.execute("mail_send_reply", args, execute_context(env)) == {
        "outcome": outcome}
    assert len(graph.requests) == 1


@pytest.mark.parametrize("answer,outcome", FAILURES)
async def test_execute_draft_send_outcomes_never_repeat(graph, answer, outcome):
    env = await setup()
    graph.on("GET", "/me/messages/AAMk-draft1=", (200, draft()))
    graph.on("POST", "/me/messages/AAMk-draft1=/send", answer)
    assert await gm.execute("mail_send_draft", await _draft_args(),
                            execute_context(env)) == {"outcome": outcome}
    assert len(graph.sent("POST", "/me/messages/AAMk-draft1=/send")) == 1
    assert len(graph.sent("GET", "/me/messages/AAMk-draft1=")) == 1


@pytest.mark.parametrize("answer,outcome", [
    (httpx.ReadTimeout("x"), "provider_error"), (httpx.ConnectError("x"), "provider_error"),
    (500, "provider_error"), (429, "throttled"), (403, "forbidden"),
])
async def test_execute_draft_reread_failure_is_not_sent(graph, answer, outcome):
    # The re-read before the send is a read: when it fails nothing left, so
    # the card says "not sent" (never unknown), and a 429 is not retried.
    env = await setup()
    graph.on("GET", "/me/messages/AAMk-draft1=", answer)
    graph.on("POST", "/me/messages/AAMk-draft1=/send", 202)
    assert await gm.execute("mail_send_draft", await _draft_args(),
                            execute_context(env)) == {"outcome": outcome}
    assert len(graph.sent("GET", "/me/messages/AAMk-draft1=")) == 1
    assert graph.sent("POST", "/me/messages/AAMk-draft1=/send") == []
    assert graph.waits == []  # type: ignore[attr-defined]


async def test_execute_draft_reread_has_its_own_short_budget(graph, monkeypatch):
    env = await setup()
    deadlines: list[float] = []
    real = gh.GraphClient._exchange

    async def spy(self, method, path, **kwargs):
        deadlines.append((method, kwargs.get("deadline", gh.TIMEOUT_SECONDS)))
        return await real(self, method, path, **kwargs)

    monkeypatch.setattr(gh.GraphClient, "_exchange", spy)
    graph.on("GET", "/me/messages/AAMk-draft1=", (200, draft()))
    graph.on("POST", "/me/messages/AAMk-draft1=/send", 202)
    assert await gm.execute("mail_send_draft", await _draft_args(),
                            execute_context(env)) == {"outcome": "sent"}
    assert deadlines == [("GET", gh.PRE_SEND_TIMEOUT_SECONDS), ("POST", gh.TIMEOUT_SECONDS)]
    assert gh.PRE_SEND_TIMEOUT_SECONDS == 15


async def test_execute_401_on_a_write(graph, monkeypatch):
    # Graph refuses the token: the auth refreshes once and re-sends the
    # refused request (not processed); its answer is the outcome. A second
    # 401 is sign_in_required; without a refresh the token is dropped.
    env = await setup()
    refreshed: list[str] = []

    async def force_refresh(self, user_id, config):
        refreshed.append(user_id)
        return "token-alice", "Bearer"

    monkeypatch.setattr(PerUserOAuth2Auth, "_force_refresh", force_refresh)
    # httpx drains the 401's body itself before the auth's re-send (inside
    # its auth loop; nothing of it reaches our code): a plain 401 here.
    graph.on("POST", "/me/sendMail", httpx.Response(401), 202)
    assert await gm.execute("mail_send", SEND_ARGS, execute_context(env)) == {"outcome": "sent"}
    assert len(graph.sent("POST", "/me/sendMail")) == 2 and refreshed == [ALICE]
    graph.requests.clear()
    graph.on("POST", "/me/sendMail", httpx.Response(401), 503)
    assert await gm.execute("mail_send", SEND_ARGS, execute_context(env)) == {
        "outcome": "outcome_unknown"}
    graph.requests.clear()
    graph.on("POST", "/me/sendMail", httpx.Response(401))
    assert await gm.execute("mail_send", SEND_ARGS, execute_context(env)) == {
        "outcome": "sign_in_required"}
    assert len(graph.sent("POST", "/me/sendMail")) == 2


async def test_execute_401_without_refresh_drops_the_token(graph):
    env = await setup()
    graph.on("POST", "/me/sendMail", 401)
    assert await gm.execute("mail_send", SEND_ARGS, execute_context(env)) == {
        "outcome": "sign_in_required"}
    assert len(graph.sent("POST", "/me/sendMail")) == 1
    async with SessionLocal() as s:
        left = (await s.execute(select(McpOAuthToken))).scalars().all()
    assert left == []


@pytest.mark.parametrize("value", [
    "bob@example.com.", '"bob"@example.com', "Bob <bob@example.com>", "<bob@example.com>",
    "bob@example.com (x@evil.example)", "bob@example.com@evil.example", "bob@@example.com",
    "bob@exämple.com", "böb@example.com", "bob@example.com\r\nBcc: x@evil.example",
    "bob\u200b@example.com", "bob@-example.com", "bob@example", "bob@[192.0.2.1]",
    "bob@exa_mple.com", "bob@example..com", "@example.com", "bob@", "", " bob@example.com",
    "bob@example.com,eve@evil.example", "bob@example.com;eve@evil.example",
])
def test_hostile_address_forms_are_refused(value):
    with pytest.raises(mc.ArgumentError):
        mc.check_address(value)
    for config in ({"recipient_domains": ["example.com"]}, {}):
        assert mc.recheck("mail_send", {**SEND_ARGS, "to": [value], "cc": []},
                          config) == "not_allowed"


@pytest.mark.parametrize("value,allowed", [
    ("bob@example.com", True), ("bob@EXAMPLE.com", True), ("Bob@Example.COM", True),
    ("bob@sub.example.com", False), ("bob@example.com.evil.example", False),
    ("bob@evilexample.com", False), ("bob@xn--exmple-cua.com", False),
    ("bob@example.org", False),
])
def test_domain_allowed_is_exact(value, allowed):
    assert mc.domain_allowed(mc.check_address(value), ["example.com"]) is allowed
    # A Unicode domain in the configuration never matches a punycode address.
    assert mc.domain_allowed("bob@xn--exmple-cua.com", ["exämple.com"]) is False


@pytest.mark.parametrize("action,args", [
    ("mail_send", SEND_ARGS), ("mail_send_reply", REPLY_ARGS)])
async def test_execute_without_mail_send_consent_is_sign_in_required(graph, action, args):
    # The stored sign-in lacks Mail.Send (granted before "Allow send" was
    # switched on): "sign in again", decided before anything is sent.
    env = await setup()
    async with SessionLocal() as s:
        await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == env["key"])
                        .values(scope="User.Read Mail.ReadWrite offline_access"))
        await s.commit()
    assert await gm.execute(action, args, execute_context(env)) == {
        "outcome": "sign_in_required"}
    assert graph.requests == []


async def test_click_through_confirmations_sends_once(graph):
    env = await setup()
    tools, _ctx = await tools_for(env)
    proposed = await tools.mail_send(["bob@example.com"], SUBJECT, BODY)
    graph.on("POST", "/me/sendMail", 202)
    async with SessionLocal() as db:
        card = await cf.get_card(db, principal=ALICE, conversation_id=env["cid"],
                                 confirmation_id=proposed["confirmation_id"])
        done = await cf.decide(db, principal=ALICE, conversation_id=env["cid"],
                               confirmation_id=proposed["confirmation_id"],
                               decision="confirm", digest=card["digest"], advanced=False)
    assert done["status"] == "done" and done["outcome"]["code"] == "sent"
    assert len(graph.sent("POST", "/me/sendMail")) == 1
    async with SessionLocal() as db:
        with pytest.raises(cf.ConfirmationRefused):
            await cf.decide(db, principal=ALICE, conversation_id=env["cid"],
                            confirmation_id=proposed["confirmation_id"],
                            decision="confirm", digest=card["digest"], advanced=False)
    assert len(graph.sent("POST", "/me/sendMail")) == 1


# ---------------------------------------------------------------------------
# Privacy: previews, stored history, logs
# ---------------------------------------------------------------------------
def test_previews_keep_no_content():
    shown = ca.preview_args("work_mail_mail_send",
                            {"to": ["bob@example.com"], "subject": SUBJECT, "body": BODY,
                             "cc": []})
    assert "bob@example.com" not in json.dumps(shown) and SUBJECT not in json.dumps(shown)
    assert ca.preview_args("work_mail_mail_search", {"query": "plans", "folder": "inbox"}) == {
        "query": "<5 chars>", "folder": "inbox"}
    result = {"messages": [{"id": "AAMk-1", "subject": SUBJECT}], "more": False}
    assert ca.activity_summary("work_mail_mail_search", result) == "mail_search: 1 messages"
    assert ca.activity_summary("work_mail_mail_read", {"id": "x", "body_chars": 12}) == (
        "mail_read: 1 message, 12 chars")
    assert ca.activity_summary("work_mail_mail_create_draft", {"draft_id": "d"}) == (
        "mail_create_draft: draft saved")
    assert ca.activity_summary("work_mail_mail_send", {"status": "awaiting_confirmation"}) == (
        "mail_send: awaiting confirmation")
    assert ca.activity_summary("work_mail_mail_read", mc.error("result_too_large")) == (
        "error: result_too_large")


async def test_no_graph_text_or_mail_in_logs(graph, caplog):
    caplog.set_level(logging.DEBUG)
    env = await setup()
    tools, _ctx = await tools_for(env)
    graph.on("GET", "/me/messages/AAMk-1",
             httpx.Response(500, text=GRAPH_TEXT), (200, message("AAMk-1")))
    graph.on("POST", "/me/sendMail", httpx.Response(503, text=GRAPH_TEXT))
    refused = await tools.mail_read("AAMk-1")
    read = await tools.mail_read("AAMk-1")
    executed = await gm.execute("mail_send", SEND_ARGS, execute_context(env))
    assert GRAPH_TEXT not in json.dumps(refused) and read["subject"] == SUBJECT
    assert executed == {"outcome": "outcome_unknown"}
    # Our code and the HTTP client only (the test's own database setup logs
    # the token it inserts at DEBUG).
    text = "\n".join(r.getMessage() for r in caplog.records
                     if not r.name.startswith(("aiosqlite", "sqlalchemy")))
    for secret in (GRAPH_TEXT, SUBJECT, "marker-body", "bob@example.com", "AAMk-1",
                   "graph.microsoft.com", "token-alice"):
        assert secret not in text


def test_card_and_recheck_of_the_contract():
    assert KIND.card("mail_send", {**SEND_ARGS, "cc": []})["fields"] == [
        {"label": "To", "value": ["bob@example.com"]}, {"label": "Subject", "value": SUBJECT}]
    with pytest.raises(ValueError):
        KIND.card("mail_send", {"to": "bob@example.com"})
    with pytest.raises(ValueError):
        KIND.card("calendar_create_event", SEND_ARGS)
    config = {"recipient_domains": ["example.com"]}
    assert KIND.recheck("mail_send", SEND_ARGS, config) is None
    assert KIND.recheck("mail_send", {**SEND_ARGS, "cc": ["x@example.org"]},
                        config) == "recipient_not_allowed"
    assert KIND.recheck("mail_send", {"to": "x"}, {}) == "not_allowed"


async def test_execute_uses_the_deciding_owner_only(graph):
    env = await setup()
    ctx = execute_context(env)
    no_owner = cf.ExecuteContext(**{**ctx.__dict__, "owner": None})
    assert await gm.execute("mail_send", SEND_ARGS, no_owner) == {"outcome": "sign_in_required"}
    other = cf.ExecuteContext(**{**ctx.__dict__, "owner": h.BOB})
    assert await gm.execute("mail_send", SEND_ARGS, other) == {"outcome": "sign_in_required"}
    assert graph.requests == []
