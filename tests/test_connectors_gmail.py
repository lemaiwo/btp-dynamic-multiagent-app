"""The ``gmail`` connector type (``agents/connectors/gmail_mail.py``) on a fake
Gmail REST API (``httpx.MockTransport``), with the real sign-in path: the
token is read by ``PerUserOAuth2Auth`` from the test database under the
signed-in principal.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_gmail.py -q
"""

# The ``env`` fixture is imported by name and taken as a parameter by the tests.
# ruff: noqa: F811
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import gmail_mail as gm  # noqa: E402
from agents.connectors import mail_contract as mc  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import McpOAuthToken, SessionLocal  # noqa: E402
from agents.oauth2 import OAuthAuthorizationRequired  # noqa: E402
from tests.connectors_gmail_helpers import (  # noqa: E402,F401
    ALICE,
    BODY,
    CAROL,
    GOOGLE_CLIENT,
    ME,
    QUERY,
    SUBJECT,
    Env,
    Exploding,
    FakeGmail,
    _draft,
    _propose,
    env,
    message,
    raw_of,
)

# ---------------------------------------------------------------------------
# The contract shared with outlook_mail (literal values: a drift fails here)
# ---------------------------------------------------------------------------
EXPECTED_TOOLS = {
    "mail_search": {"query": "", "folder": "inbox", "unread_only": False, "days": 30,
                    "limit": 10},
    "mail_read": {"message_id": None, "start": 0},
    "mail_create_draft": {"to": None, "subject": None, "body": None, "cc": None},
    "mail_create_reply_draft": {"message_id": None, "body": None, "reply_all": False},
    "mail_send": {"to": None, "subject": None, "body": None, "cc": None},
    "mail_send_reply": {"message_id": None, "body": None, "reply_all": False},
    "mail_send_draft": {"draft_id": None},
}


def _signature(tool: Any) -> dict[str, Any]:
    schema = tool.function_schema.json_schema
    return {name: prop.get("default") for name, prop in schema["properties"].items()}


async def test_tool_names_and_arguments_follow_the_mail_contract(env: Env) -> None:
    tools = await env.tools()
    assert {name: _signature(tool) for name, tool in tools.items()} == EXPECTED_TOOLS
    for name in ("mail_search", "mail_read"):
        assert mc.DATA_NOTE in tools[name].description
    for name in ("mail_send", "mail_send_reply", "mail_send_draft"):
        assert mc.SEND_NOTE in tools[name].description


async def test_send_tools_do_not_exist_without_allow_send(env: Env) -> None:
    for config in ({**env.config, "allow_send": False}, {"client_id": GOOGLE_CLIENT}):
        tools = await env.tools(config)
        assert sorted(tools) == ["mail_create_draft", "mail_create_reply_draft",
                                 "mail_read", "mail_search"]


def test_the_type_uses_the_shared_contract() -> None:
    kind = ctypes.TYPES["gmail"]
    assert kind.card_actions == ("mail_send", "mail_send_reply", "mail_send_draft")
    assert kind.activity is mc.ACTIVITY
    assert kind.actions({"allow_send": True}) == kind.card_actions
    assert kind.actions({"allow_send": "true"}) == ()


def test_cards_have_the_contract_shape() -> None:
    kind = ctypes.TYPES["gmail"]
    assert kind.card("mail_send", {"account": "alice@example.com", "to": [CAROL], "cc": [],
                                   "subject": "Hi", "body": "Text"}) == {
        "title": "Send mail", "account": "alice@example.com",
        "fields": [{"label": "To", "value": [CAROL]}, {"label": "Subject", "value": "Hi"}],
        "body": "Text"}
    assert kind.card("mail_send_reply", {
        "account": "a@example.com", "message_id": "18c", "reply_all": True, "to": [CAROL],
        "cc": ["dan@example.org"], "subject": "Plans", "body": "Yes", "thread_id": "t",
        "in_reply_to": "<m@x.org>", "references": "<m@x.org>"}) == {
        "title": "Send reply", "account": "a@example.com",
        "fields": [{"label": "To", "value": [CAROL]}, {"label": "Cc", "value": ["dan@example.org"]},
                   {"label": "In reply to", "value": "Plans"}],
        "body": "Yes"}
    assert kind.card("mail_send_draft", {
        "account": "", "draft_id": "r-1", "to": [CAROL], "cc": [], "bcc": ["eve@example.org"],
        "subject": "S", "body": "B", "body_digest": mc.body_digest("B"),
        "draft_message_id": "19"}) == {
        "title": "Send draft", "account": "",
        "fields": [{"label": "To", "value": [CAROL]},
                   {"label": "Bcc", "value": ["eve@example.org"]},
                   {"label": "Subject", "value": "S"}],
        "body": "B"}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
async def test_search_builds_the_query_and_answers_summaries(env: Env) -> None:
    env.fake.messages["18c0a1b2c3d4e5f6"] = message(subject="Plans\u202e\x07 now")
    env.fake.listing_token = "next"
    answer = await env.call("mail_search", query="from:carol", folder="sent",
                            unread_only=True, days=7, limit=5)
    listing = env.fake.requests[0]
    assert listing.url.path == f"{ME}/messages"
    assert listing.url.params["q"] == "in:sent newer_than:7d is:unread from:carol"
    assert listing.url.params["maxResults"] == "5"
    meta = env.fake.requests[1]
    assert meta.url.params["format"] == "metadata"
    assert answer == {"more": True, "messages": [{
        "id": "18c0a1b2c3d4e5f6", "subject": "Plans now",
        "from": {"name": "Carol Example", "address": CAROL},
        "received": "2025-12-24T10:00:00Z", "preview": "Confidential & numbers",
        "is_read": False, "has_attachments": False}]}
    assert ca.activity_summary("g_mail_mail_search", answer) == "mail_search: 1 messages"


async def test_search_of_drafts_answers_draft_ids(env: Env) -> None:
    env.fake.drafts["r-5551"] = {"id": "r-5551", "message": message("19aa", labels=("DRAFT",))}
    answer = await env.call("mail_search", folder="drafts")
    assert env.fake.requests[0].url.path == f"{ME}/drafts"
    assert [m["id"] for m in answer["messages"]] == ["r-5551"]
    read = await env.call("mail_read", message_id="r-5551")
    assert env.fake.requests[-1].url.path == f"{ME}/drafts/r-5551"
    assert read["body"] == BODY


async def test_archive_folder_query(env: Env) -> None:
    await env.call("mail_search", folder="archive")
    assert env.fake.requests[0].url.params["q"] == (
        "-in:inbox -in:sent -in:drafts -in:chats newer_than:30d")


async def test_read_answers_the_body_in_parts(env: Env) -> None:
    long_body = "x" * 25_000 + "\x00tail"
    env.fake.messages["18c1"] = message(
        "18c1", body=long_body, cc="Dan <dan@example.org>", attachments=(("q.pdf", 1234),))
    first = await env.call("mail_read", message_id="18c1")
    assert first["body_chars"] == 25_004 and len(first["body"]) == 20_000
    assert first["start"] == 0 and first["next_start"] == 20_000
    assert first["cc"] == [{"name": "Dan", "address": "dan@example.org"}]
    assert first["attachments"] == [{"name": "q.pdf", "size": 1234}]
    second = await env.call("mail_read", message_id="18c1", start=20_000)
    assert second["body"].endswith("xtail") and second["next_start"] is None
    assert ca.activity_summary("g_mail_mail_read", second) == "mail_read: 1 message, 25004 chars"
    beyond = await env.call("mail_read", message_id="18c1", start=25_004)
    assert beyond["error"]["code"] == "invalid_argument" and beyond["error"]["argument"] == "start"


async def test_read_of_an_html_body(env: Env) -> None:
    env.fake.messages["18c2"] = message("18c2", html_body=(
        "<html><head><style>p{color:red}</style></head><body><p>Hello&nbsp;<b>you</b></p>"
        "<script>alert(1)</script><div>Line two</div></body></html>"))
    answer = await env.call("mail_read", message_id="18c2")
    assert answer["body"] == "Hello\xa0you\n\nLine two"


@pytest.mark.parametrize("bad", ["../profile", "a/b", "x" * 129, "", "18c?q=1"])
async def test_ids_are_checked_before_anything_is_sent(env: Env, bad: str) -> None:
    answer = await env.call("mail_read", message_id=bad)
    assert answer["error"] == {"code": "invalid_argument", "argument": "message_id",
                               "message": mc.ERROR_MESSAGES["invalid_argument"],
                               "rule": "must be an id as a tool answered it"}
    assert env.fake.requests == []


@pytest.mark.parametrize(("args", "argument"), [
    ({"folder": "spam"}, "folder"), ({"days": 0}, "days"), ({"limit": 26}, "limit"),
    ({"query": "q" * 201}, "query"), ({"query": "a\nb"}, "query")])
async def test_search_arguments_are_refused(env: Env, args: dict[str, Any],
                                            argument: str) -> None:
    answer = await env.call("mail_search", **args)
    assert answer["error"]["code"] == "invalid_argument"
    assert answer["error"]["argument"] == argument
    assert env.fake.requests == []


@pytest.mark.parametrize(("status", "code"), [
    (400, "provider_error"), (404, "not_found"), (500, "provider_error"),
    (503, "provider_error"), (302, "provider_error")])
async def test_error_statuses_are_fixed_codes_and_bodies_are_never_read(
        env: Env, status: int, code: str) -> None:
    env.fake.hook = lambda r: httpx.Response(status, stream=Exploding(),
                                             headers={"Location": "https://evil.example/"})
    answer = await env.call("mail_search", query=QUERY)
    assert answer == {"error": {"code": code, "message": mc.ERROR_MESSAGES[code]}}


@pytest.mark.parametrize(("body", "code"), [
    ({"error": {"errors": [{"reason": "rateLimitExceeded"}]}}, "throttled"),
    ({"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}, "throttled"),
    ({"error": {"status": "RESOURCE_EXHAUSTED"}}, "throttled"),
    ({"error": {"errors": [{"reason": "insufficientPermissions",
                            "message": "marker-gmail-403"}]}}, "forbidden"),
    ("not json", "forbidden")])
async def test_a_rate_limit_403_is_throttled(env: Env, body: Any, code: str) -> None:
    content = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    env.fake.hook = lambda r: httpx.Response(403, content=content)
    answer = await env.call("mail_search")
    assert answer == {"error": {"code": code, "message": mc.ERROR_MESSAGES[code]}}
    # A rate limit is repeated like a 429 by a read; a refusal is not.
    assert len(env.fake.requests) == (4 if code == "throttled" else 1)


async def test_a_read_repeats_a_429_three_times_then_throttled(env: Env) -> None:
    env.fake.hook = lambda r: httpx.Response(429, headers={"Retry-After": "120"})
    answer = await env.call("mail_search")
    assert answer["error"]["code"] == "throttled"
    assert len(env.fake.requests) == 4
    assert env.fake.waits == [10.0, 10.0, 10.0]


async def test_a_read_recovers_after_one_429(env: Env) -> None:
    seen: list[int] = []

    def once(request: httpx.Request) -> httpx.Response | None:
        seen.append(1)
        return httpx.Response(429, headers={"Retry-After": "2"}) if len(seen) == 1 else None

    env.fake.hook = once
    answer = await env.call("mail_search")
    assert answer == {"messages": [], "more": False}
    assert env.fake.waits == [2.0]


async def test_transport_failures_and_oversized_answers(env: Env) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to marker-host")

    env.fake.hook = boom
    assert (await env.call("mail_search"))["error"]["code"] == "unreachable"
    env.fake.hook = lambda r: httpx.Response(200, content=b"x" * (4 * 1024 * 1024 + 1))
    assert (await env.call("mail_search"))["error"]["code"] == "result_too_large"
    env.fake.hook = lambda r: httpx.Response(200, content=b"not json")
    assert (await env.call("mail_search"))["error"]["code"] == "provider_error"


async def test_an_answer_over_the_tool_cap_is_refused(env: Env, monkeypatch) -> None:
    env.fake.messages["18c3"] = message("18c3")
    monkeypatch.setattr(gm, "RESULT_MAX", 100)
    assert (await env.call("mail_read", message_id="18c3"))["error"]["code"] == (
        "result_too_large")


async def test_without_a_token_the_sign_in_is_asked_for(env: Env) -> None:
    async with SessionLocal() as s:
        from sqlalchemy import delete

        await s.execute(delete(McpOAuthToken))
        await s.commit()
    with pytest.raises(OAuthAuthorizationRequired):
        await env.call("mail_search")
    assert env.fake.requests == []


# ---------------------------------------------------------------------------
# Drafts (nothing leaves)
# ---------------------------------------------------------------------------
async def test_create_draft_builds_the_mime_with_the_standard_library(env: Env) -> None:
    answer = await env.call("mail_create_draft", to=[CAROL], cc=["dan@example.org"],
                            subject=SUBJECT, body=BODY)
    assert answer == {"draft_id": "r-10001"}
    sent = raw_of(env.fake.posts[0])
    assert env.fake.posts[0].url.path == f"{ME}/drafts"
    assert (sent["To"], sent["Cc"], sent["Subject"]) == (CAROL, "dan@example.org", SUBJECT)
    assert sent.get_content().strip() == BODY
    assert ca.activity_summary("g_mail_mail_create_draft", answer) == (
        "mail_create_draft: draft saved")


@pytest.mark.parametrize(("args", "argument"), [
    ({"subject": "Hi\r\nBcc: eve@example.org"}, "subject"),
    ({"subject": "Hi\nthere"}, "subject"),
    ({"to": ["carol@example.org\r\nBcc: eve@example.org"]}, "to"),
    ({"to": ["Carol <carol@example.org>"]}, "to"),
    ({"cc": ["dan@example.org\x00"]}, "cc"),
    ({"to": [f"p{i}@example.org" for i in range(21)]}, "to"),
    ({"body": "a\x07b"}, "body"),
    ({"subject": "s" * 256}, "subject")])
async def test_header_injection_and_limits_are_refused(env: Env, args: dict[str, Any],
                                                      argument: str) -> None:
    full = {"to": [CAROL], "subject": "Hi", "body": "Text", **args}
    for tool in ("mail_create_draft", "mail_send"):
        answer = await env.call(tool, **full)
        assert answer["error"]["code"] == "invalid_argument", tool
        assert answer["error"]["argument"] == argument
    assert env.fake.posts == [] and await env.rows() == []


def test_build_raw_refuses_unsafe_headers_whatever_the_caller_checked() -> None:
    with pytest.raises(ValueError):
        gm.build_raw(to=[CAROL], cc=[], subject="a\rb", body="x")
    with pytest.raises(ValueError):
        gm.build_raw(to=[CAROL], cc=[], subject="s", body="x", in_reply_to="<a@b>\r\nX: y")
    with pytest.raises(ValueError):
        gm.build_raw(to=["x@y\nz"], cc=[], subject="s", body="x")


async def test_reply_draft_threads_and_takes_recipients_from_the_message(env: Env) -> None:
    env.fake.messages["18c4"] = message(
        "18c4", reply_to="Team <team@example.org>", cc="Dan <dan@example.org>",
        to="alice@example.com, Frank <frank@example.org>", refs="<r0@example.org>")
    answer = await env.call("mail_create_reply_draft", message_id="18c4", body="Thanks",
                            reply_all=True)
    assert answer == {"draft_id": "r-10001"}
    post = env.fake.posts[0]
    assert json.loads(post.content)["message"]["threadId"] == "18c0aaaabbbbcccc"
    sent = raw_of(post)
    assert sent["To"] == "team@example.org, frank@example.org"
    assert sent["Cc"] == "dan@example.org"
    assert sent["Subject"] == f"Re: {SUBJECT}"
    assert sent["In-Reply-To"] == "<m1@example.org>"
    assert sent["References"] == "<r0@example.org> <m1@example.org>"


# ---------------------------------------------------------------------------
# Proposals (the card) and the executor
# ---------------------------------------------------------------------------
async def test_mail_send_proposes_and_sends_nothing(env: Env) -> None:
    answer = await env.call("mail_send", to=[CAROL], subject=SUBJECT, body=BODY)
    assert answer["status"] == "awaiting_confirmation"
    assert env.fake.posts == []
    (card,) = env.cards
    assert card["action"] == "mail_send" and card["title"] == "Send mail"
    assert card["account"] == "alice@example.com"
    assert card["fields"] == [{"label": "To", "value": [CAROL]},
                              {"label": "Subject", "value": SUBJECT}]
    assert card["body"] == BODY
    assert ca.activity_summary("g_mail_mail_send", answer) == "mail_send: awaiting confirmation"


async def test_recipient_domains_at_the_proposal(env: Env) -> None:
    config = {**env.config, "recipient_domains": ["example.com"]}
    ctx = env.ctx(config)
    tools = (await ctypes.TYPES["gmail"].build_toolset(ctx)).tools
    answer = await tools["mail_send"].function(to=[CAROL], subject="s", body="b")
    assert answer == {"error": {"code": "recipient_not_allowed",
                                "message": mc.ERROR_MESSAGES["recipient_not_allowed"]}}
    assert await env.rows() == [] and env.cards == []
    ok = await tools["mail_send"].function(to=["bob@example.com"], subject="s", body="b")
    assert ok["status"] == "awaiting_confirmation"
    for closer in ctx.closers:
        await closer()


async def test_a_reply_card_names_the_recipients_read_from_the_message(env: Env) -> None:
    env.fake.messages["18c5"] = message("18c5", cc="Dan <dan@example.org>")
    answer = await env.call("mail_send_reply", message_id="18c5", body="Agreed",
                            reply_all=True)
    assert answer["status"] == "awaiting_confirmation" and env.fake.posts == []
    (card,) = env.cards
    assert card["title"] == "Send reply"
    assert card["fields"] == [{"label": "To", "value": [CAROL]},
                              {"label": "Cc", "value": ["dan@example.org"]},
                              {"label": "In reply to", "value": SUBJECT}]
    (row,) = await env.rows()
    stored = json.loads(row.args_json)["args"]
    assert stored["to"] == [CAROL] and stored["thread_id"] == "18c0aaaabbbbcccc"
    assert stored["in_reply_to"] == "<m1@example.org>"


@pytest.mark.parametrize(("frm", "to", "rule"), [
    ("Alice <alice@example.com>", "", "this message has nobody to reply to"),
    ("Group: ;", "alice@example.com", "a recipient of this message has no usable address"),
    ("Odd <not-an-address>", "alice@example.com",
     "a recipient of this message has no usable address"),
    ("carol@example.org; dan@example.org", "alice@example.com",
     "a recipient of this message has no usable address")])
async def test_a_reply_without_a_usable_sender_is_refused(env: Env, frm: str, to: str,
                                                         rule: str) -> None:
    """The same rule texts as outlook_mail (graph_mail.reply_recipients)."""
    env.fake.messages["18c9"] = message("18c9", frm=frm, to=to)
    answer = await env.call("mail_send_reply", message_id="18c9", body="Hi")
    assert answer["error"]["code"] == "invalid_argument"
    assert answer["error"]["rule"] == rule and await env.rows() == []


async def test_a_reply_to_a_message_of_mine_goes_to_its_recipients(env: Env) -> None:
    env.fake.messages["18c6"] = message("18c6", frm="Alice <alice@example.com>",
                                        to="Carol <carol@example.org>", labels=("SENT",))
    await env.call("mail_send_reply", message_id="18c6", body="Follow-up")
    assert env.cards[0]["fields"][0] == {"label": "To", "value": [CAROL]}
