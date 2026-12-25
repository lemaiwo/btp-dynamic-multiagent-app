"""The shared harness of the ``gmail`` connector tests: a fake Gmail REST
API on ``httpx.MockTransport`` (``FakeGmail``), message and draft builders,
and the ``env`` fixture (a gmail entry enabled for the user, their token in
the test database, a conversation, the signed-in principal bound).

Imported by ``tests/test_connectors_gmail.py`` and
``tests/test_connectors_gmail_send.py``; import the ``env`` fixture by name.
"""

from __future__ import annotations

import base64
import email
import json
from datetime import datetime, timedelta, timezone
from email import policy
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update

from agents.auth import current_principal
from agents.connectors import confirmations as cf
from agents.connectors import gmail_http as gh
from agents.connectors import store as cs
from agents.connectors import turn as ct
from agents.connectors import types as ctypes
from agents.db import ChatConfirmation, McpOAuthToken, SessionLocal, upsert_user_token
from tests import connectors_confirm_helpers as h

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
            html_alt: str | None = None,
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
        if html_alt is not None:
            text_parts.append({"mimeType": "text/html", "filename": "",
                               "body": {"data": b64(html_alt)}})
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
            if found is None:
                return httpx.Response(404)
            if params.get("format") == "raw":
                # Stands in for the RFC 822 bytes: any change of the draft
                # changes them.
                raw = base64.urlsafe_b64encode(json.dumps(
                    found["message"], sort_keys=True).encode()).decode()
                found = {"id": found["id"], "message": {"id": found["message"]["id"],
                                                        "raw": raw}}
            return httpx.Response(200, json=found)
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
        await s.execute(delete(McpOAuthToken))
        await s.commit()
    fake = FakeGmail()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(gh, "_sleep", no_sleep)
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


class Exploding(httpx.AsyncByteStream):
    """A body that must never be read."""

    async def __aiter__(self):  # type: ignore[override]
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        return None


def _draft(draft_id: str = "r-777", message_id: str = "19d1", **kw: Any) -> dict[str, Any]:
    return {"id": draft_id, "message": message(message_id, labels=("DRAFT",), **kw)}


async def _propose(env: Env, action: str) -> None:
    """One pending request of ``action`` (its card in ``env.cards``)."""
    if action == "mail_send":
        answer = await env.call("mail_send", to=[CAROL], subject="s", body="b")
    elif action == "mail_send_reply":
        env.fake.messages["18c7"] = message("18c7")
        answer = await env.call("mail_send_reply", message_id="18c7", body="b")
    else:
        env.fake.drafts["r-777"] = _draft()
        answer = await env.call("mail_send_draft", draft_id="r-777")
    assert answer["status"] == "awaiting_confirmation"
