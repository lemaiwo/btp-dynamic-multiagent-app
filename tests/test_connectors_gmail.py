"""The ``gmail`` connector type (``agents/connectors/gmail_mail.py``) on a fake
Gmail REST API (``httpx.MockTransport``), with the real sign-in path: the
token is read by ``PerUserOAuth2Auth`` from the test database under the
signed-in principal.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_gmail.py -q
"""

from __future__ import annotations

import base64
import email
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from email import policy
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.auth import current_principal  # noqa: E402
from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import gmail_mail as gm  # noqa: E402
from agents.connectors import mail_contract as mc  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import ChatConfirmation, McpOAuthToken, SessionLocal, upsert_user_token  # noqa: E402
from agents.oauth2 import OAuthAuthorizationRequired  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402

ALICE = h.ALICE
GOOGLE_CLIENT = "123456-abcdef.apps.googleusercontent.com"
ME = "/gmail/v1/users/me"
# Markers of mail content: none may reach a log line, an error or a preview.
SUBJECT = "Merger plans zq7Gm"
BODY = "Confidential numbers marker-gbody-5521"
QUERY = "budget marker-gquery-8812"
CAROL = "carol@example.org"


def gmail_entry(slug: str = "g_mail", **config: Any) -> dict[str, Any]:
    cfg = {"client_id": GOOGLE_CLIENT, "allow_send": True}
    cfg.update(config)
    return {"slug": slug, "type": "gmail", "name": "Work Gmail", "description": "",
            "enabled": True, "audience": "everyone", "config": cfg,
            "secret": {"client_secret": h.SECRET}}


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def message(mid: str = "18c0a1b2c3d4e5f6", *, frm: str = f"Carol Example <{CAROL}>",
            to: str = "Alice <alice@example.com>", cc: str = "", bcc: str = "",
            subject: str = SUBJECT, body: str = BODY, html_body: str | None = None,
            labels: tuple[str, ...] = ("INBOX", "UNREAD"), msgid: str = "<m1@example.org>",
            refs: str = "", reply_to: str = "", thread: str = "18c0aaaabbbbcccc",
            attachments: tuple[tuple[str, int], ...] = ()) -> dict[str, Any]:
    headers = [{"name": "From", "value": frm}, {"name": "To", "value": to},
               {"name": "Subject", "value": subject}, {"name": "Message-ID", "value": msgid}]
    for name, value in (("Cc", cc), ("Bcc", bcc), ("References", refs),
                        ("Reply-To", reply_to)):
        if value:
            headers.append({"name": name, "value": value})
    if html_body is not None:
        text_parts = [{"mimeType": "text/html", "filename": "",
                       "body": {"data": b64(html_body)}}]
    else:
        text_parts = [{"mimeType": "text/plain", "filename": "", "body": {"data": b64(body)}}]
    parts = [{"mimeType": "multipart/alternative", "parts": text_parts}]
    for name, size in attachments:
        parts.append({"mimeType": "application/pdf", "filename": name,
                      "body": {"attachmentId": "ANGjdJ", "size": size}})
    return {"id": mid, "threadId": thread, "labelIds": list(labels),
            "snippet": "Confidential &amp; numbers", "internalDate": "1766570400000",
            "payload": {"mimeType": "multipart/mixed" if attachments else "multipart/alternative",
                        "headers": headers, "parts": parts}}


class FakeGmail:
    """The Gmail endpoints the type calls; records every request."""

    def __init__(self) -> None:
        self.messages: dict[str, dict[str, Any]] = {}
        self.drafts: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.own = "alice@example.com"
        self.listing_token = ""
        self.hook: Any = None  # (request) -> Response | None, or raises
        self.created = 0

    @property
    def posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("Authorization") != "Bearer at-google":
            return httpx.Response(401)
        if self.hook is not None:
            answer = self.hook(request)
            if answer is not None:
                return answer
        path = request.url.path
        params = request.url.params
        if path == f"{ME}/profile":
            return httpx.Response(200, json={"emailAddress": self.own})
        if path == f"{ME}/messages" and request.method == "GET":
            stubs = [{"id": m, "threadId": "t"} for m in self.messages]
            limit = int(params.get("maxResults", "10"))
            answer = {"messages": stubs[:limit]}
            if self.listing_token:
                answer["nextPageToken"] = self.listing_token
            return httpx.Response(200, json=answer)
        if path == f"{ME}/drafts" and request.method == "GET":
            return httpx.Response(200, json={"drafts": [
                {"id": d, "message": {"id": v["message"]["id"]}} for d, v in self.drafts.items()]})
        if path.startswith(f"{ME}/messages/") and request.method == "GET":
            found = self.messages.get(path.rsplit("/", 1)[1]) or next(
                (d["message"] for d in self.drafts.values()
                 if d["message"]["id"] == path.rsplit("/", 1)[1]), None)
            if found is None:
                return httpx.Response(404)
            if params.get("format") == "metadata":
                found = {**found, "payload": {"mimeType": found["payload"]["mimeType"],
                                              "headers": found["payload"]["headers"]}}
            return httpx.Response(200, json=found)
        if path.startswith(f"{ME}/drafts/") and request.method == "GET":
            found = self.drafts.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=found) if found else httpx.Response(404)
        if path == f"{ME}/drafts" and request.method == "POST":
            self.created += 1
            return httpx.Response(200, json={"id": f"r-{self.created}0001",
                                             "message": {"id": "19aa"}})
        if path in (f"{ME}/messages/send", f"{ME}/drafts/send"):
            return httpx.Response(200, json={"id": "19ffeeddccbbaa00", "threadId": "t",
                                             "labelIds": ["SENT"]})
        return httpx.Response(404)


def raw_of(request: httpx.Request) -> email.message.EmailMessage:
    body = json.loads(request.content)
    raw = (body.get("message") or body)["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)


class Env:
    def __init__(self, fake: FakeGmail, row: Any, cid: str, mid: str) -> None:
        self.fake, self.row, self.cid, self.mid = fake, row, cid, mid
        self.cards: list[dict[str, Any]] = []
        self.config = cs.config_of(row)
        self.key = cs.sign_in_key_of(row)

    def ctx(self, config: dict[str, Any] | None = None) -> ct.TurnContext:
        return ct.TurnContext(
            connector_id=self.row.id, slug=self.row.slug, name=self.row.name, type="gmail",
            kind="personal", status="connected", config=config or self.config,
            principal=ALICE, owner=ALICE, sign_in_key=self.key, conversation_id=self.cid,
            access="basic", propose=cf.ProposeContext(ALICE, self.cid, self.mid,
                                                      emit=self.cards.append))

    async def tools(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        ctx = self.ctx(config)
        toolset = await ctypes.TYPES["gmail"].build_toolset(ctx)
        self.closers = ctx.closers
        return toolset.tools

    async def call(self, name: str, **kwargs: Any) -> Any:
        tools = await self.tools()
        try:
            return await tools[name].function(**kwargs)
        finally:
            for closer in self.closers:
                await closer()

    def exec_ctx(self, config: dict[str, Any] | None = None) -> cf.ExecuteContext:
        return cf.ExecuteContext(principal=ALICE, conversation_id=self.cid,
                                 confirmation_id="c1", connector_id=self.row.id,
                                 slug=self.row.slug, type="gmail",
                                 config=config or self.config, owner=ALICE,
                                 sign_in_key=self.key)

    async def rows(self) -> list[ChatConfirmation]:
        async with SessionLocal() as s:
            return list((await s.execute(select(ChatConfirmation))).scalars())

    async def confirm(self, card: dict[str, Any]) -> dict[str, Any]:
        async with SessionLocal() as db:
            answer = await cf.decide(db, principal=ALICE, conversation_id=self.cid,
                                     confirmation_id=card["id"], decision="confirm",
                                     digest=card["digest"], advanced=False)
        await cf.drain(5)
        return answer


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    await h.fresh_db()
    async with SessionLocal() as s:
        from sqlalchemy import delete

        await s.execute(delete(McpOAuthToken))
        await s.commit()
    fake = FakeGmail()
    monkeypatch.setattr(gm, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(gm, "_sleep", no_sleep)
    fake.waits = waits  # type: ignore[attr-defined]
    row = await h.make_connector(gmail_entry())
    await h.enable_for(ALICE, row.id)
    async with SessionLocal() as s:
        await upsert_user_token(
            s, user_id=ALICE, server_key=cs.sign_in_key_of(row), access_token="at-google",
            refresh_token="rt", scope=" ".join(ctypes.GMAIL_SCOPES),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        await s.execute(update(McpOAuthToken).values(account_label="alice@example.com"))
        await s.commit()
    cid = await h.make_conversation(ALICE)
    mid = await h.make_message(cid)
    token = current_principal.set(ALICE)
    yield Env(fake, row, cid, mid)
    current_principal.reset(token)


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


class Exploding(httpx.AsyncByteStream):
    """A body that must never be read."""

    async def __aiter__(self):  # type: ignore[override]
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize(("status", "code"), [
    (400, "provider_error"), (403, "forbidden"), (404, "not_found"), (500, "provider_error"),
    (503, "provider_error"), (302, "provider_error")])
async def test_error_statuses_are_fixed_codes_and_bodies_are_never_read(
        env: Env, status: int, code: str) -> None:
    env.fake.hook = lambda r: httpx.Response(status, stream=Exploding(),
                                             headers={"Location": "https://evil.example/"})
    answer = await env.call("mail_search", query=QUERY)
    assert answer == {"error": {"code": code, "message": mc.ERROR_MESSAGES[code]}}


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


@pytest.mark.parametrize(("frm", "rule"), [
    ("Group: ;", "this message has nobody to reply to"),
    ("Odd <not-an-address>", "a recipient of this message has no usable address")])
async def test_a_reply_without_a_usable_sender_is_refused(env: Env, frm: str,
                                                         rule: str) -> None:
    """The same rule texts as outlook_mail (graph_mail.reply_recipients)."""
    env.fake.messages["18c9"] = message("18c9", frm=frm)
    answer = await env.call("mail_send_reply", message_id="18c9", body="Hi")
    assert answer["error"]["code"] == "invalid_argument"
    assert answer["error"]["rule"] == rule and await env.rows() == []


async def test_a_reply_to_a_message_of_mine_goes_to_its_recipients(env: Env) -> None:
    env.fake.messages["18c6"] = message("18c6", frm="Alice <alice@example.com>",
                                        to="Carol <carol@example.org>", labels=("SENT",))
    await env.call("mail_send_reply", message_id="18c6", body="Follow-up")
    assert env.cards[0]["fields"][0] == {"label": "To", "value": [CAROL]}


async def test_execute_sends_the_stored_arguments_exactly_once(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], cc=["dan@example.org"], subject=SUBJECT, body=BODY)
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["status"] == "done" and answer["outcome"]["code"] == "sent"
    (post,) = env.fake.posts
    assert post.url.path == f"{ME}/messages/send"
    sent = raw_of(post)
    assert (sent["To"], sent["Cc"], sent["Subject"]) == (CAROL, "dan@example.org", SUBJECT)
    assert sent["Bcc"] is None
    assert len(env.fake.requests) == 1


async def test_execute_a_reply_threads_it(env: Env) -> None:
    env.fake.messages["18c7"] = message("18c7")
    await env.call("mail_send_reply", message_id="18c7", body="Yes")
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "sent"
    (post,) = env.fake.posts
    assert json.loads(post.content)["threadId"] == "18c0aaaabbbbcccc"
    sent = raw_of(post)
    assert (sent["To"], sent["Subject"], sent["In-Reply-To"]) == (
        CAROL, f"Re: {SUBJECT}", "<m1@example.org>")


@pytest.mark.parametrize(("failure", "outcome"), [
    (lambda r: httpx.Response(500, stream=Exploding()), "outcome_unknown"),
    (lambda r: httpx.Response(502), "outcome_unknown"),
    (lambda r: httpx.Response(307, headers={"Location": "https://x.example/"}), "outcome_unknown"),
    (lambda r: httpx.Response(200, json={"no": "id"}), "outcome_unknown"),
    (lambda r: httpx.Response(200, content=b"<html>"), "outcome_unknown"),
    ("read_timeout", "outcome_unknown"),
    ("remote_closed", "outcome_unknown"),
    ("connect", "provider_error"),
    (lambda r: httpx.Response(429, headers={"Retry-After": "1"}), "throttled"),
    (lambda r: httpx.Response(403), "forbidden"),
    (lambda r: httpx.Response(400), "provider_error")])
async def test_send_failures_are_never_repeated(env: Env, failure: Any, outcome: str) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    env.fake.requests.clear()

    def hook(request: httpx.Request) -> httpx.Response | None:
        if request.method != "POST":
            return None
        if failure == "read_timeout":
            raise httpx.ReadTimeout("slow marker-host")
        if failure == "remote_closed":
            raise httpx.RemoteProtocolError("closed")
        if failure == "connect":
            raise httpx.ConnectError("refused")
        return failure(request)

    env.fake.hook = hook
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == outcome
    assert answer["status"] == ("unknown" if outcome == "outcome_unknown" else "failed")
    assert len(env.fake.posts) == 1


async def test_our_own_deadline_after_send_is_outcome_unknown(env: Env, monkeypatch) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    monkeypatch.setattr(gm, "TIMEOUT_SECONDS", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        import asyncio

        await asyncio.sleep(1)
        return httpx.Response(200, json={"id": "19ff"})

    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            env.fake.requests.append(request)
            return await slow(request)

    monkeypatch.setattr(gm, "HTTP_TRANSPORT", Slow())
    args = json.loads((await env.rows())[0].args_json)["args"]
    answer = await ctypes.TYPES["gmail"].execute("mail_send", args, env.exec_ctx())
    assert answer == {"outcome": "outcome_unknown"}
    assert len(env.fake.posts) == 1


async def test_recipient_domains_at_the_click_and_before_the_call(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    args = json.loads((await env.rows())[0].args_json)["args"]
    narrowed = {**env.config, "recipient_domains": ["example.com"]}
    kind = ctypes.TYPES["gmail"]
    assert kind.recheck("mail_send", args, narrowed) == "recipient_not_allowed"
    env.fake.requests.clear()
    assert await kind.execute("mail_send", args, env.exec_ctx(narrowed)) == {
        "outcome": "recipient_not_allowed"}
    assert env.fake.requests == []


async def test_execute_without_a_token_is_sign_in_required(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    args = json.loads((await env.rows())[0].args_json)["args"]
    async with SessionLocal() as s:
        from sqlalchemy import delete

        await s.execute(delete(McpOAuthToken))
        await s.commit()
    env.fake.requests.clear()
    assert await ctypes.TYPES["gmail"].execute("mail_send", args, env.exec_ctx()) == {
        "outcome": "sign_in_required"}
    assert env.fake.requests == []


async def test_execute_needs_the_deciding_users_token_key(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    args = json.loads((await env.rows())[0].args_json)["args"]
    env.fake.requests.clear()
    no_owner = cf.ExecuteContext(principal=ALICE, conversation_id=env.cid,
                                 confirmation_id="c1", connector_id=env.row.id,
                                 slug=env.row.slug, type="gmail", config=env.config)
    kind = ctypes.TYPES["gmail"]
    assert await kind.execute("mail_send", args, no_owner) == {"outcome": "sign_in_required"}
    other = cf.ExecuteContext(**{**no_owner.__dict__, "owner": "bob@example.com"})
    assert await kind.execute("mail_send", args, other) == {"outcome": "sign_in_required"}
    assert env.fake.requests == []


async def test_execute_refuses_stored_arguments_that_are_not_safe(env: Env) -> None:
    kind = ctypes.TYPES["gmail"]
    bad = {"account": "", "to": [CAROL], "cc": [], "subject": "x\r\nBcc: eve@example.org",
           "body": "b"}
    assert await kind.execute("mail_send", bad, env.exec_ctx()) == {"outcome": "not_allowed"}
    assert env.fake.requests == []


def _draft(draft_id: str = "r-777", message_id: str = "19d1", **kw: Any) -> dict[str, Any]:
    return {"id": draft_id, "message": message(message_id, labels=("DRAFT",), **kw)}


async def test_send_draft_card_shows_what_the_draft_holds(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft(to=f"Carol <{CAROL}>", bcc="eve@example.org")
    answer = await env.call("mail_send_draft", draft_id="r-777")
    assert answer["status"] == "awaiting_confirmation"
    (card,) = env.cards
    assert card["fields"] == [{"label": "To", "value": [CAROL]},
                              {"label": "Bcc", "value": ["eve@example.org"]},
                              {"label": "Subject", "value": SUBJECT}]
    assert card["body"] == BODY
    stored = json.loads((await env.rows())[0].args_json)["args"]
    assert stored["body_digest"] == mc.body_digest(BODY)
    assert stored["draft_message_id"] == "19d1"


async def test_a_draft_with_attachments_is_refused(env: Env) -> None:
    env.fake.drafts["r-778"] = _draft("r-778", attachments=(("x.pdf", 10),))
    answer = await env.call("mail_send_draft", draft_id="r-778")
    assert answer["error"] == {"code": "invalid_argument", "argument": "draft_id",
                               "rule": "a draft with attachments is sent from the mail app",
                               "message": mc.ERROR_MESSAGES["invalid_argument"]}
    assert await env.rows() == []


async def test_a_draft_bcc_outside_the_domains_is_refused(env: Env) -> None:
    env.fake.drafts["r-779"] = _draft("r-779", to="bob@example.com", bcc="eve@example.org")
    ctx = env.ctx({**env.config, "recipient_domains": ["example.com"]})
    tools = (await ctypes.TYPES["gmail"].build_toolset(ctx)).tools
    answer = await tools["mail_send_draft"].function(draft_id="r-779")
    assert answer["error"]["code"] == "recipient_not_allowed"
    for closer in ctx.closers:
        await closer()


async def test_an_unchanged_draft_is_sent_once(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft()
    await env.call("mail_send_draft", draft_id="r-777")
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "sent"
    (post,) = env.fake.posts
    assert post.url.path == f"{ME}/drafts/send"
    assert json.loads(post.content) == {"id": "r-777"}


@pytest.mark.parametrize("change", [
    {"message_id": "19d2"}, {"body": "Other text"}, {"subject": "Other"},
    {"cc": "zed@example.org"}, {"bcc": "eve@example.org"},
    {"attachments": (("a.pdf", 5),)}])
async def test_a_changed_draft_is_not_sent(env: Env, change: dict[str, Any]) -> None:
    env.fake.drafts["r-777"] = _draft()
    await env.call("mail_send_draft", draft_id="r-777")
    env.fake.drafts["r-777"] = _draft(**{"message_id": "19d1", **change})
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "draft_changed"
    assert env.fake.posts == []


async def test_a_deleted_draft_is_not_found(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft()
    await env.call("mail_send_draft", draft_id="r-777")
    del env.fake.drafts["r-777"]
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "not_found" and env.fake.posts == []


# ---------------------------------------------------------------------------
# Privacy: no mail text in a log line, an error or a preview
# ---------------------------------------------------------------------------
async def test_no_mail_text_reaches_the_log_or_a_preview(
        env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    env.fake.messages["18c8"] = message("18c8")
    env.fake.drafts["r-777"] = _draft()
    search = await env.call("mail_search", query=QUERY)
    read = await env.call("mail_read", message_id="18c8")
    await env.call("mail_send", to=[CAROL], subject=SUBJECT, body=BODY)
    await env.call("mail_send_draft", draft_id="r-777")
    env.fake.hook = lambda r: httpx.Response(500) if r.method == "POST" else None
    await env.confirm(env.cards[0])
    # The database driver's own DEBUG lines carry statement parameters (the
    # stored confirmation row): not the app's log lines.
    text = "\n".join(r.getMessage() for r in caplog.records
                     if not r.name.startswith(("aiosqlite", "sqlalchemy")))
    assert any(r.name.startswith("agents.connectors") for r in caplog.records)
    for marker in (SUBJECT, BODY, QUERY, "marker-gquery", CAROL, "users/me/messages?"):
        assert marker not in text
    for name, content in (("g_mail_mail_search", search), ("g_mail_mail_read", read)):
        line = ca.activity_summary(name, content)
        assert SUBJECT not in line and BODY not in line and CAROL not in line
    shown = ca.preview_args("g_mail_mail_send", {"to": [CAROL], "subject": SUBJECT,
                                                 "body": BODY})
    assert CAROL not in json.dumps(shown) and SUBJECT not in json.dumps(shown)
    assert ca.preview_args("g_mail_mail_search", {"query": QUERY})["query"] == "<25 chars>"


async def test_errors_carry_no_gmail_text(env: Env) -> None:
    env.fake.hook = lambda r: httpx.Response(
        403, json={"error": {"message": "Insufficient marker-gmail-text"}})
    answer = await env.call("mail_search", query=QUERY)
    assert "marker" not in json.dumps(answer)
    assert answer == {"error": {"code": "forbidden", "message": mc.ERROR_MESSAGES["forbidden"]}}
