"""Shared harness of the confirmation tests (``agents/connectors/confirmations.py``).

A test double connector type stands in for the real ``outlook_mail`` type of
the registry: its configuration is read by the real gate (so an entry is
stored exactly as the admin routes store it), while ``card``, ``recheck`` and
``execute`` are scripted here, since the real types are later tasks. The
double records every ``execute`` call, so a test can count what was sent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete

from agents.connectors import store as cstore
from agents.connectors import types as ctypes
from agents.db import (
    ChatConfirmation,
    ChatConversation,
    ChatMessage,
    ChatUserConnector,
    Connector,
    SessionLocal,
    init_db,
)

TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "11111111-2222-3333-4444-555555555555"
SECRET = "S3cr3t~value.xyz"
ALICE = "alice@example.com"
BOB = "bob@example.com"
ADMIN = "admin@example.com"
# What a mail could ask the model to send: it must never reach a log line.
SUBJECT = "Quarterly figures zq7Xk"
BODY = "Please find the numbers below. marker-body-9fd2"


def mail_entry(slug: str = "work_mail", **config: Any) -> dict[str, Any]:
    cfg = {"tenant": TENANT, "client_id": CLIENT, "allow_send": True}
    cfg.update(config)
    return {"slug": slug, "type": "outlook_mail", "name": "Work mail", "description": "",
            "enabled": True, "audience": "everyone", "config": cfg,
            "secret": {"client_secret": SECRET}}


def send_args(to: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    args = {"to": to or ["bob@example.com"], "cc": [], "subject": SUBJECT, "body": BODY,
            "account": "alice@example.com"}
    args.update(extra)
    return args


@dataclass
class FakeMailType(ctypes.OutlookMailType):
    """``outlook_mail`` with a scripted card, re-check and executor."""

    calls: list[tuple[str, dict[str, Any], Any]] = field(default_factory=list)
    outcome: dict[str, Any] = field(default_factory=lambda: {"outcome": "sent"})
    gate: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    raise_exc: BaseException | None = None
    card_fails: bool = False

    def __hash__(self) -> int:
        return id(self)

    def card(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.card_fails:
            raise ValueError("cannot render")
        return {
            "title": {"mail_send": "Send mail"}.get(action, "Send"),
            "account": args.get("account", ""),
            "fields": [{"label": "To", "value": list(args.get("to", []))},
                       {"label": "Cc", "value": list(args.get("cc", []))},
                       {"label": "Subject", "value": args.get("subject", "")}],
            "body": args.get("body", ""),
        }

    def recheck(self, action: str, args: dict[str, Any],
                config: dict[str, Any]) -> str | None:
        domains = config.get("recipient_domains")
        if domains:
            for address in [*args.get("to", []), *args.get("cc", [])]:
                if address.rsplit("@", 1)[-1] not in domains:
                    return "recipient_not_allowed"
        return None

    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        self.calls.append((action, args, context))
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.raise_exc is not None:
            raise self.raise_exc
        return dict(self.outcome)


def install_fake(monkeypatch: Any) -> FakeMailType:
    fake = FakeMailType()
    monkeypatch.setitem(ctypes.TYPES, "outlook_mail", fake)
    return fake


async def wipe() -> None:
    async with SessionLocal() as s:
        for model in (ChatConfirmation, ChatUserConnector, Connector, ChatMessage,
                      ChatConversation):
            await s.execute(delete(model))
        await s.commit()


async def fresh_db() -> None:
    await init_db()
    await wipe()


async def make_connector(data: dict[str, Any] | None = None) -> Connector:
    async with SessionLocal() as s:
        return await cstore.create_connector(s, data or mail_entry(), principal=ADMIN)


async def enable_for(principal: str, connector_id: str, advanced: bool = False) -> None:
    async with SessionLocal() as s:
        await cstore.set_user_enabled(s, principal, connector_id, True, advanced=advanced)


async def make_conversation(principal: str = ALICE, kind: str = "chat") -> str:
    async with SessionLocal() as s:
        conv = ChatConversation(principal=principal, title="t", status="idle", kind=kind)
        s.add(conv)
        await s.commit()
        return conv.id


async def make_message(conversation_id: str, position: int = 2, parts: str | None = None) -> str:
    async with SessionLocal() as s:
        msg = ChatMessage(conversation_id=conversation_id, position=position, role="assistant",
                          status="running", parts_json=parts)
        s.add(msg)
        await s.commit()
        return msg.id
