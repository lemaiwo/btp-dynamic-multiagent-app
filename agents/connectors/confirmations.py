"""Confirmation before anything leaves: the cards of the connector library.

**The threat.** Text inside a mail, a page or a tool result steers the model
into sending or changing something. So a connector tool that sends (a mail,
a meeting, a post, a write of a generic MCP tool) never sends: it calls
:func:`propose`, which stores the request and shows the user a card; only the
user's click on that card (:func:`decide`) sends, and what it sends is what
was stored.

**Proposing** (:func:`propose`, called by a type's tool with arguments the
type has validated and completed with what the server read itself: a reply's
recipients, a draft's content, an event before its change). In one
transaction, under the conversation's lock: the conversation is the caller's
own regular chat; the entry is switched on by the admin, enabled by the user,
of an audience the conversation's access allows; the action is one of the
type's ``actions`` for the entry's configuration as it is now; the arguments
are plain JSON (no NaN, no tuple, no bytes, string keys) of at most
:data:`MAX_ARGS_CHARS` in canonical form; the type's ``recheck`` passes; the
type's ``card`` renders them; at most :data:`MAX_PER_TURN` requests per turn
(the turn's assistant message) and :data:`MAX_PENDING` pending ones per
conversation. Then one ``chat_confirmations`` row, ``pending``, expiring after
:data:`TTL`, and the card goes to the turn (``ProposeContext.emit``). The tool
answers ``{status: "awaiting_confirmation", confirmation_id, note}``; a
refusal is ``{"error": {code, message}}`` with a fixed text.

**What is stored is what is executed.** ``args_json`` holds the canonical JSON
(sorted keys, no spaces, UTF-8) of ``{action, args, connector_id, type}`` and
``digest`` is SHA-256 of exactly those bytes. The card (:func:`card`) is a
pure function of the stored row: title, account, every field and the body
come from the type's ``card`` over the stored arguments, never from model
text that was not validated into them. The decision checks the digest of the
stored bytes again (a row changed behind it is refused) and the digest the
client sends (the card the user saw); the executor gets the arguments parsed
from those bytes.

**The state machine** (``status``)::

    pending --decline--------------------------------> declined
    pending --TTL / disconnect / entry deleted-------> expired
    pending --confirm, entry no longer allows it-----> failed (nothing sent)
    pending --confirm: ONE conditional UPDATE--------> sending
    sending --executor: success----------------------> done
    sending --executor: refused before/at sending----> failed
    sending --timeout, lost connection, odd answer---> unknown
    sending --app restarted (startup sweep)----------> unknown

Every transition is a conditional ``UPDATE ... WHERE status = <from>`` judged
by its rowcount (no ``RETURNING``: SAP HANA has none), so a second click, a
click racing the expiry or a second instance's click finds the row moved and
gets a 409. ``sending`` is the intent stamp: committed before the outside
call, so a crash during the call leaves a row the startup sweep marks
``unknown``, never "not sent" and never sent twice. A call is made at most
once: nothing is retried, and a timeout (:data:`EXECUTE_SECONDS`, our own
``asyncio.timeout``), an exception, or an answer outside the closed outcome
codes is ``unknown`` ("check before you try again").

**The executor** runs in its own task (created in the request, so it copies
the deciding user's context: the JWT a per-user sign-in may need) with its own
database sessions, awaited through ``asyncio.shield``: a client that goes away
does not cancel the send. Right before the call it reads the entry, the
user's enablement, the audience and the configuration again and asks the
type's ``recheck`` (a narrowed ``recipient_domains``): a refusal there is
``failed`` and nothing is sent. The same checks also run before the claim, so
a click on a request the entry no longer allows is a 409 that records the
reason (``failed`` with ``connector_unavailable``, ``not_allowed`` or the
type's code).

**What the model learns, and the sweeps** (expiry, disconnect, the startup
sweep, the retention pass) are ``agents.connectors.confirm_outcomes``.

**Logged**: one INFO line per proposal, decision and outcome, naming the
confirmation id, the connector slug, the action, the principal and the fixed
outcome code; never an argument, a card field, a result or an exception's
text (an executor's exception is logged by its class).

**Assumes one app instance** for the startup sweep, like the other startup
sweeps; the claim itself holds across instances (it is a row update).

Statements run on SQLite, Postgres and HANA: ``args_json`` and
``result_text`` (``Text``) are never compared, ordered or grouped; ``IN``
lists go in chunks of 500.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agents.connectors.store import sign_in_key_of
from agents.connectors.types import CARD_ACTIONS as CARD_ACTIONS  # re-exported
from agents.connectors.types import KINDS, MCP_RUN_ACTION, TYPES
from agents.db import (
    ChatConfirmation,
    ChatConversation,
    ChatUserConnector,
    Connector,
    McpOAuthToken,
    SessionLocal,
    as_utc,
    begin_exclusive_write,
    has_row_locks,
)

logger = logging.getLogger(__name__)

# The kind of a regular conversation (``agents.webchat.store.CHAT``; not
# imported: the web chat imports this module).
CHAT = "chat"
TTL = timedelta(minutes=30)
MAX_PER_TURN = 5
MAX_PENDING = 5
# Our own deadline of one execution; past it the outcome is unknown.
EXECUTE_SECONDS = 60.0
RESULT_MAX = 4000
CUT_MARK = " …[cut]"
MAX_ARGS_CHARS = 100_000
_MAX_DEPTH = 32
_CHUNK = 500
ID_RE = re.compile(r"[0-9a-f-]{1,36}")

PENDING, SENDING, DONE, DECLINED, EXPIRED, FAILED, UNKNOWN = (
    "pending", "sending", "done", "declined", "expired", "failed", "unknown")
STATUSES = (PENDING, SENDING, DONE, DECLINED, EXPIRED, FAILED, UNKNOWN)
DECIDED_STATUSES = (DONE, DECLINED, EXPIRED, FAILED, UNKNOWN)
DECISIONS = ("confirm", "decline")

# The closed outcome codes of an execution (the plan's list).
SUCCESS_OUTCOMES = frozenset({"sent", "created", "updated", "cancelled", "done"})
FAILURE_OUTCOMES = frozenset({
    "not_allowed", "connector_unavailable", "disconnected", "sign_in_required",
    "recipient_not_allowed", "draft_changed", "event_changed", "not_found", "forbidden",
    "throttled", "provider_error",
    # the tool ran and itself reported an error (an MCP result with isError):
    # final, never repeated; it may have done part of its work
    "tool_error",
})
UNKNOWN_OUTCOME = "outcome_unknown"

# Fixed texts of every outcome code a card can carry.
OUTCOME_MESSAGES: dict[str, str] = {
    "sent": "Sent.",
    "created": "Meeting created.",
    "updated": "Meeting changed.",
    "cancelled": "Meeting cancelled.",
    "done": "Done.",
    "declined": "Not sent: you chose not to send it.",
    "expired": "Expired: nothing was sent.",
    "connector_removed": "Not sent: the connector was removed.",
    "disconnected": "Not sent: the connector was disconnected.",
    "not_allowed": "Not sent: the connector no longer allows this.",
    "connector_unavailable": "Not sent: the connector is no longer available.",
    "sign_in_required": "Not sent: sign in to the connector again.",
    "recipient_not_allowed": "Not sent: a recipient is not allowed.",
    "draft_changed": "Not sent: the draft changed since this card was made.",
    "event_changed": "Not changed: the meeting changed since this card was made.",
    "not_found": "Not sent: it no longer exists.",
    "forbidden": "Not sent: the account may not do this.",
    "throttled": "Not sent: the service is busy. Ask again in a moment.",
    "provider_error": "Not sent: the service refused it.",
    "tool_error": "The tool ran and reported an error.",
    UNKNOWN_OUTCOME: "The outcome is unknown: check before you try again.",
}

# The card title by action (a type may give its own; this is the fallback).
TITLES = {
    "mail_send": "Send mail",
    "mail_send_reply": "Send reply",
    "mail_send_draft": "Send draft",
    "calendar_create_event": "Create meeting",
    "calendar_update_event": "Change meeting",
    "calendar_cancel_event": "Cancel meeting",
}
REMOVED_CONNECTOR_NAME = "Removed connector"
# The card's ``action`` is one of ``CARD_ACTIONS`` (each type declares its
# part); a stored action its type does not declare is shown as this, and is
# never confirmed (the decision refuses it).
UNKNOWN_ACTION = "unknown"

# Refusals of the routes (``ConfirmationRefused``).
NOT_FOUND = "No such confirmation"
EXPIRED_TEXT = "This request has expired."
DECIDED_TEXT = "This request was already decided."
CHANGED_TEXT = "This request changed: reload it."
UNAVAILABLE_TEXT = "This request can no longer be sent."

# Answers of ``propose`` to the model.
AWAITING_NOTE = (
    "The user now sees a confirmation card showing exactly what will be sent. Nothing "
    "has been sent yet: do not say it was sent or done. Ask the user to check the card; "
    "the outcome is reported to you in a later turn.")
ARGS_REFUSED = "The request could not be prepared: its arguments are not valid."
FORBIDDEN_TEXT = "This connector does not allow this here."
RECIPIENT_TEXT = "A recipient is not allowed for this connector."
TURN_LIMIT_TEXT = (f"At most {MAX_PER_TURN} requests can wait for a confirmation per "
                   "answer. Nothing more was prepared.")
PENDING_LIMIT_TEXT = (f"{MAX_PENDING} requests already wait for the user's confirmation "
                      "in this conversation. Ask the user to decide on them first.")
STORE_FAILED_TEXT = "The request could not be prepared. Nothing was sent."
_TOOL_MESSAGES = {
    "invalid_argument": ARGS_REFUSED,
    "forbidden": FORBIDDEN_TEXT,
    "recipient_not_allowed": RECIPIENT_TEXT,
    "provider_error": STORE_FAILED_TEXT,
}

# ---------------------------------------------------------------------------
# Errors and contexts
# ---------------------------------------------------------------------------
class ConfirmationRefused(Exception):
    """A refused read or decision: ``status`` (404 / 409) and a fixed ``detail``."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _not_found() -> ConfirmationRefused:
    return ConfirmationRefused(404, NOT_FOUND)


@dataclass
class ProposeContext:
    """What a turn's sending tools act for; set by the turn, never by a tool
    argument. ``message_id`` is the turn's assistant message (the per-turn
    cap counts it); ``emit`` receives the card of each stored request (the
    web chat stores ``{"type": "confirm", "id": card["id"]}`` and streams the
    card as a ``confirm`` event)."""

    principal: str
    conversation_id: str
    message_id: str
    emit: Callable[[dict[str, Any]], None] = field(default=lambda _card: None)


@dataclass(frozen=True)
class ExecuteContext:
    """What a type's ``execute`` gets besides the stored arguments: who
    decided, where, and the entry as read right before the call (its
    configuration checked again). The executor reads a secret itself
    (``agents.connectors.store.secret_of``)."""

    principal: str
    conversation_id: str
    confirmation_id: str
    connector_id: str
    slug: str
    type: str
    config: dict[str, Any]
    # The deciding user's token key (``signin.token_owner()`` in the deciding
    # request's context; None for a principal that has none) and the entry's
    # sign-in key (None for kinds without a sign-in).
    owner: str | None = None
    sign_in_key: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    utc = as_utc(value)
    return None if utc is None else utc.isoformat().replace("+00:00", "Z")


def _tool_error(code: str, message: str | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message or _TOOL_MESSAGES[code]}}


# ---------------------------------------------------------------------------
# Canonical arguments and the digest
# ---------------------------------------------------------------------------
def _check_plain(value: Any, depth: int = 0) -> None:
    """Plain JSON only, so the stored bytes parse back to exactly ``value``:
    a tuple would come back a list, a float NaN is no JSON at all."""
    if depth > _MAX_DEPTH:
        raise ValueError("too deep")
    if value is None or isinstance(value, (bool, str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("not finite")
        return
    if isinstance(value, list):
        for item in value:
            _check_plain(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("key")
            _check_plain(item, depth + 1)
        return
    raise ValueError("type")


def canonical(*, action: str, connector_id: str, type_: str, args: Any) -> str:
    """The stored form of a request: canonical JSON of ``{action, args,
    connector_id, type}``. ``ValueError`` for arguments that are not a plain
    JSON object, hold a lone surrogate, or pass :data:`MAX_ARGS_CHARS`."""
    if not isinstance(args, dict):
        raise ValueError("args")
    _check_plain(args)
    text = json.dumps({"action": action, "args": args, "connector_id": connector_id,
                       "type": type_}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("encoding") from None
    if len(text) > MAX_ARGS_CHARS:
        raise ValueError("size")
    return text


def digest_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _envelope(row: ChatConfirmation) -> dict[str, Any] | None:
    """The stored request, or None when it does not read as one."""
    try:
        value = json.loads(row.args_json or "")
    except ValueError:
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("args"), dict)
            or not isinstance(value.get("type"), str)
            or value.get("action") != row.action
            or value.get("connector_id") != row.connector_id):
        return None
    return value


def _intact(row: ChatConfirmation) -> bool:
    """The stored bytes still have the stored digest."""
    return hmac.compare_digest(digest_of(row.args_json or ""), row.digest or "")


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------
def default_title(action: str, args: dict[str, Any]) -> str:
    tool = args.get("tool")
    if action == MCP_RUN_ACTION and isinstance(tool, str) and tool:
        return f"Run {tool}"
    return TITLES.get(action, "Request")


def _field_value(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (str, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, list) and all(isinstance(v, (str, int)) and not isinstance(v, bool)
                                       for v in value):
        return list(value)
    raise ValueError("field value")


def _render(type_name: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
    """Title, account, fields and body of a request by its type's ``card``.
    ``ValueError`` when the type is unknown or its answer is not a card: such
    a request is never stored, and never confirmed."""
    kind = TYPES.get(type_name)
    if kind is None:
        raise ValueError("type")
    raw = kind.card(action, args)
    if not isinstance(raw, dict):
        raise ValueError("card")
    title = raw.get("title")
    account = raw.get("account")
    body = raw.get("body")
    fields_in = raw.get("fields")
    if fields_in is None:
        fields_in = []
    if not isinstance(fields_in, list):
        raise ValueError("fields")
    fields = []
    for item in fields_in:
        if not isinstance(item, dict) or not isinstance(item.get("label"), str):
            raise ValueError("field")
        fields.append({"label": item["label"], "value": _field_value(item.get("value"))})
    if account is not None and not isinstance(account, str):
        raise ValueError("account")
    if body is not None and not isinstance(body, str):
        raise ValueError("body")
    return {
        "title": title if isinstance(title, str) and title.strip() else default_title(
            action, args),
        "account": account or "",
        "fields": fields,
        "body": body or "",
    }


def _shown(row: ChatConfirmation, envelope: dict[str, Any] | None) -> dict[str, Any]:
    args = envelope["args"] if envelope else {}
    if envelope is not None:
        try:
            return _render(envelope["type"], row.action, args)
        except Exception as exc:  # noqa: BLE001 - a record that no longer renders
            logger.warning("connector confirmation %s: its card does not render (%s)",
                           row.id, type(exc).__name__)
    return {"title": default_title(row.action, args), "account": "", "fields": [],
            "body": ""}


# Kinds whose requests do not go out as the user: the card shows no account,
# whatever the type's card names (the web chat says "Shared access").
NO_ACCOUNT_KINDS = ("shared", "agent_tools")


def _kind_of(connector: Connector | None) -> str | None:
    """The entry's kind as it is stored now (its type over its configuration),
    or None when it cannot be told (the entry is gone, its type unknown)."""
    if connector is None:
        return None
    kind_type = TYPES.get(connector.type)
    if kind_type is None:
        return None
    try:
        value = kind_type.kind(_config_of(connector))
    except Exception:  # noqa: BLE001 - a stored config the type cannot read
        return None
    return value if value in KINDS else None


def _account(shown: dict[str, Any], kind: str | None,
             account_label: str | None) -> str | None:
    """Who acts, as the card shows it: for an entry that acts as the user, the
    type's account, else the label of the user's own sign-in to the entry;
    never on a shared one, never when the kind is unknown; empty is null."""
    if kind is None or kind in NO_ACCOUNT_KINDS:
        return None
    return shown.get("account") or account_label or None


async def _sign_in_labels(db: AsyncSession,
                          connectors: list[Connector | None]) -> dict[str, str]:
    """The account labels of the CALLER's sign-ins (``signin.token_owner()``,
    the request's own principal) to these entries, by sign-in key; only for
    entries that act as the user. Never another user's token row."""
    from agents.connectors import signin  # signin imports this module's outcomes

    owner = signin.token_owner()
    if owner is None:
        return {}
    keys = sorted({key for c in connectors
                   if c is not None and _kind_of(c) not in (None, *NO_ACCOUNT_KINDS)
                   and (key := sign_in_key_of(c))})
    if not keys:
        return {}
    found = await db.execute(
        select(McpOAuthToken.server_key, McpOAuthToken.account_label)
        .where(McpOAuthToken.user_id == owner, McpOAuthToken.server_key.in_(keys)))
    return {key: label for key, label in found.all() if label}


def _label_for(labels: dict[str, str], connector: Connector | None) -> str | None:
    if connector is None or not labels:
        return None
    key = sign_in_key_of(connector)
    return labels.get(key) if key else None


def card(row: ChatConfirmation, connector: Connector | None, *,
         now: datetime | None = None, account_label: str | None = None) -> dict[str, Any]:
    """The Card of the contract, from the stored row alone (plus the entry's
    current name; a deleted entry is :data:`REMOVED_CONNECTOR_NAME`). A
    pending row past its expiry is shown ``expired`` (the next write records
    it)."""
    envelope = _envelope(row)
    shown = _shown(row, envelope)
    type_name = envelope["type"] if envelope else (
        connector.type if connector is not None else "")
    kind = TYPES.get(type_name)
    action = row.action if kind is not None and row.action in kind.card_actions else (
        UNKNOWN_ACTION)
    entry_kind = _kind_of(connector)
    status, code = row.status, row.outcome_code
    if status == PENDING and as_utc(row.expires_at) <= (now or _now()):
        status, code = EXPIRED, "expired"
    outcome = None
    if code:
        outcome = {"code": code, "message": OUTCOME_MESSAGES.get(
            code, OUTCOME_MESSAGES[UNKNOWN_OUTCOME])}
    return {
        "id": row.id,
        "connector": {
            "id": row.connector_id,
            "name": connector.name if connector is not None else REMOVED_CONNECTOR_NAME,
            "type": type_name,
            "kind": entry_kind,
        },
        "connector_type": type_name,
        "action": action,
        "title": shown["title"],
        "account": _account(shown, entry_kind, account_label),
        "fields": shown["fields"],
        "body": shown["body"],
        "status": status,
        "outcome": outcome,
        "created_at": _iso(row.created_at),
        "expires_at": _iso(row.expires_at),
        "decided_at": _iso(row.decided_at),
        "digest": row.digest,
    }


# ---------------------------------------------------------------------------
# Proposing
# ---------------------------------------------------------------------------
async def _user_enabled(db: AsyncSession, principal: str, connector_id: str) -> bool:
    found = await db.execute(select(ChatUserConnector.id).where(
        ChatUserConnector.principal == principal,
        ChatUserConnector.connector_id == connector_id))
    return found.first() is not None


def _config_of(row: Connector) -> dict[str, Any]:
    try:
        value = json.loads(row.config_json or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def _check_entry(
    db: AsyncSession, *, principal: str, connector_id: str, type_: str | None,
    action: str, args: dict[str, Any] | None, advanced: bool,
) -> tuple[str | None, Connector | None, dict[str, Any]]:
    """The entry as it is now, for this user and action: ``(refusal code,
    row, checked config)``; the code is None when the request may go. One
    rule for the proposal, the click and the executor."""
    row = (await db.execute(select(Connector).where(Connector.id == connector_id))
           ).scalar_one_or_none()
    if row is None or not row.enabled or (type_ is not None and row.type != type_):
        return "connector_unavailable", row, {}
    if row.audience == "advanced" and not advanced:
        return "connector_unavailable", row, {}
    if not await _user_enabled(db, principal, connector_id):
        return "connector_unavailable", row, {}
    kind = TYPES.get(row.type)
    if kind is None:
        return "connector_unavailable", row, {}
    try:
        config = kind.check_config(_config_of(row))
    except ValueError:
        return "connector_unavailable", row, {}
    if action not in kind.actions(config):
        return "not_allowed", row, config
    if args is not None:
        code = kind.recheck(action, args, config)
        if code:
            return (code if code in FAILURE_OUTCOMES else "not_allowed"), row, config
    return None, row, config


async def _lock_conversation(db: AsyncSession, ctx: ProposeContext) -> str | None:
    """The access of the caller's own regular conversation, locked for this
    transaction (so the caps hold for tools that run at once); None when it
    is not the caller's or not a chat."""
    await begin_exclusive_write(db)
    query = select(ChatConversation.access).where(
        ChatConversation.id == ctx.conversation_id,
        ChatConversation.principal == ctx.principal,
        ChatConversation.kind == CHAT)
    if has_row_locks(db):
        query = query.with_for_update()
    found = (await db.execute(query)).first()
    return None if found is None else (found[0] or "basic")


async def _count(db: AsyncSession, *conditions: Any) -> int:
    rows = await db.execute(select(ChatConfirmation.id).where(*conditions))
    return len(rows.all())


async def _propose(db: AsyncSession, ctx: ProposeContext, connector_id: str, action: str,
                   args: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    access = await _lock_conversation(db, ctx)
    if access is None:
        return _tool_error("forbidden"), None
    refusal, row, config = await _check_entry(
        db, principal=ctx.principal, connector_id=connector_id, type_=None, action=action,
        args=None, advanced=access == "advanced")
    if refusal or row is None:
        return _tool_error("forbidden"), None
    try:
        text = canonical(action=action, connector_id=connector_id, type_=row.type, args=args)
    except (ValueError, TypeError, RecursionError):
        return _tool_error("invalid_argument"), None
    stored_args = json.loads(text)["args"]
    code = TYPES[row.type].recheck(action, stored_args, config)
    if code:
        return _tool_error("recipient_not_allowed" if code == "recipient_not_allowed"
                           else "forbidden"), None
    try:
        _render(row.type, action, stored_args)
    except Exception as exc:  # noqa: BLE001 - a card that cannot be shown is never stored
        logger.warning("connector %s: the card of %s does not render (%s)", row.slug, action,
                       type(exc).__name__)
        return _tool_error("invalid_argument"), None
    now = _now()
    if await _count(db, ChatConfirmation.message_id == ctx.message_id,
                    ChatConfirmation.conversation_id == ctx.conversation_id) >= MAX_PER_TURN:
        return _tool_error("confirmation_limit", TURN_LIMIT_TEXT), None
    if await _count(db, ChatConfirmation.conversation_id == ctx.conversation_id,
                    ChatConfirmation.status == PENDING,
                    ChatConfirmation.expires_at > now) >= MAX_PENDING:
        return _tool_error("confirmation_limit", PENDING_LIMIT_TEXT), None
    stored = ChatConfirmation(
        id=str(uuid.uuid4()), principal=ctx.principal, conversation_id=ctx.conversation_id,
        message_id=ctx.message_id, connector_id=connector_id, action=action, args_json=text,
        digest=digest_of(text), status=PENDING, created_at=now, expires_at=now + TTL,
        reported=0)
    db.add(stored)
    labels = await _sign_in_labels(db, [row])
    shown = card(stored, row, now=now, account_label=_label_for(labels, row))
    slug = row.slug
    await db.commit()
    logger.info("connector confirmation %s proposed: connector %s, action %s, principal %s",
                stored.id, slug, action, ctx.principal)
    return {"status": "awaiting_confirmation", "confirmation_id": stored.id,
            "note": AWAITING_NOTE}, shown


async def propose(ctx: ProposeContext, *, connector_id: str, action: str,
                  args: Any) -> dict[str, Any]:
    """Store a request for the user's confirmation and emit its card; the
    tool's answer. Never raises (a database failure is ``provider_error``,
    nothing stored)."""
    try:
        async with SessionLocal() as db:
            answer, shown = await _propose(db, ctx, connector_id, action, args)
    except Exception as exc:  # noqa: BLE001 - never a raise into the model's tool call
        logger.warning("a connector confirmation could not be stored (%s)",
                       type(exc).__name__)
        return _tool_error("provider_error")
    if shown is not None:
        try:
            ctx.emit(shown)
        except Exception as exc:  # noqa: BLE001 - the row stands; the page reads it again
            logger.warning("connector confirmation %s: its card could not be emitted (%s)",
                           shown["id"], type(exc).__name__)
    return answer


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def owned_query(principal: str, conversation_id: str) -> Any:
    return (select(ChatConfirmation, Connector)
            .join(ChatConversation, ChatConversation.id == ChatConfirmation.conversation_id)
            .outerjoin(Connector, Connector.id == ChatConfirmation.connector_id)
            .where(ChatConfirmation.principal == principal,
                   ChatConfirmation.conversation_id == conversation_id,
                   ChatConversation.principal == principal,
                   ChatConversation.kind == CHAT)
            .execution_options(populate_existing=True))


async def _owned(db: AsyncSession, *, principal: str, conversation_id: str,
                 confirmation_id: Any) -> tuple[ChatConfirmation, Connector | None]:
    """The row with its entry, only for its own user in their own regular
    conversation; anything else is the one 404."""
    if not isinstance(confirmation_id, str) or not ID_RE.fullmatch(confirmation_id) \
            or not isinstance(conversation_id, str) or not isinstance(principal, str):
        raise _not_found()
    found = (await db.execute(owned_query(principal, conversation_id).where(
        ChatConfirmation.id == confirmation_id))).first()
    if found is None:
        raise _not_found()
    return found[0], found[1]


async def _close(db: AsyncSession, confirmation_id: str, status: str, code: str, *,
                 only_unexpired: bool) -> bool:
    """``pending -> status`` with ``code``, in one conditional UPDATE;
    whether this call made it."""
    now = _now()
    conditions = [ChatConfirmation.id == confirmation_id, ChatConfirmation.status == PENDING]
    if only_unexpired:
        conditions.append(ChatConfirmation.expires_at > now)
    result = await db.execute(
        update(ChatConfirmation).where(*conditions)
        .values(status=status, outcome_code=code, decided_at=now)
        .execution_options(synchronize_session=False))
    await db.commit()
    return result.rowcount == 1


async def check_owned(db: AsyncSession, *, principal: str, conversation_id: str,
                      confirmation_id: Any) -> None:
    """The 404 of the routes, before a body is read."""
    await _owned(db, principal=principal, conversation_id=conversation_id,
                 confirmation_id=confirmation_id)


async def get_card(db: AsyncSession, *, principal: str, conversation_id: str,
                   confirmation_id: Any) -> dict[str, Any]:
    """The current card; a pending row past its expiry is recorded
    ``expired`` here."""
    row, connector = await _owned(db, principal=principal, conversation_id=conversation_id,
                                  confirmation_id=confirmation_id)
    if row.status == PENDING and as_utc(row.expires_at) <= _now():
        await _close(db, row.id, EXPIRED, "expired", only_unexpired=False)
        row, connector = await _owned(db, principal=principal,
                                      conversation_id=conversation_id,
                                      confirmation_id=confirmation_id)
    labels = await _sign_in_labels(db, [connector])
    return card(row, connector, account_label=_label_for(labels, connector))


async def cards_for(db: AsyncSession, conversation_id: str,
                    principal: str) -> dict[str, dict[str, Any]]:
    """Every card of one conversation by id, in one query (the conversation
    detail answers each stored ``confirm`` part as its card)."""
    pairs = (await db.execute(owned_query(principal, conversation_id))).all()
    labels = await _sign_in_labels(db, [connector for _row, connector in pairs])
    now = _now()
    return {row.id: card(row, connector, now=now,
                         account_label=_label_for(labels, connector))
            for row, connector in pairs}


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------
async def _lost(db: AsyncSession, *, principal: str, conversation_id: str,
                confirmation_id: str) -> ConfirmationRefused:
    """Why a conditional UPDATE did not win: expired, or decided meanwhile."""
    row, _ = await _owned(db, principal=principal, conversation_id=conversation_id,
                          confirmation_id=confirmation_id)
    if row.status == EXPIRED or (row.status == PENDING and as_utc(row.expires_at) <= _now()):
        return ConfirmationRefused(409, EXPIRED_TEXT)
    return ConfirmationRefused(409, DECIDED_TEXT)


async def _claim(db: AsyncSession, confirmation_id: str, digest: str) -> bool:
    """THE claim: ``pending -> sending`` in one conditional UPDATE (still
    pending, not expired, the digest unchanged), committed before anything is
    sent. Whether this call won."""
    now = _now()
    result = await db.execute(
        update(ChatConfirmation)
        .where(ChatConfirmation.id == confirmation_id, ChatConfirmation.status == PENDING,
               ChatConfirmation.expires_at > now, ChatConfirmation.digest == digest)
        .values(status=SENDING, decided_at=now)
        .execution_options(synchronize_session=False))
    await db.commit()
    return result.rowcount == 1


_TASKS: set[asyncio.Task[None]] = set()


async def decide(
    db: AsyncSession, *, principal: str, conversation_id: str, confirmation_id: Any,
    decision: str, digest: Any, advanced: bool,
) -> dict[str, Any]:
    """Confirm or decline one request as ``principal`` (who must own it, in
    their own regular conversation ``conversation_id``) and answer the card
    as it is afterwards: ``declined``; for a confirm ``done``, ``failed`` or
    ``unknown`` (the decision was taken also when the execution failed).

    ``advanced``: the caller's role allows entries of audience ``advanced``.
    Raises :class:`ConfirmationRefused`: 404 :data:`NOT_FOUND`; 409
    :data:`EXPIRED_TEXT`, :data:`DECIDED_TEXT`, :data:`CHANGED_TEXT` (the
    digest sent is not the card's, or the stored bytes no longer have their
    digest), :data:`UNAVAILABLE_TEXT` (the entry no longer allows it: the row
    is recorded ``failed`` with the reason and nothing is sent).
    """
    if decision not in DECISIONS:
        raise ValueError("decision")
    row, _connector = await _owned(db, principal=principal, conversation_id=conversation_id,
                                   confirmation_id=confirmation_id)
    cid = row.id
    if row.status == PENDING and as_utc(row.expires_at) <= _now():
        await _close(db, cid, EXPIRED, "expired", only_unexpired=False)
        raise ConfirmationRefused(409, EXPIRED_TEXT)
    if row.status != PENDING:
        raise ConfirmationRefused(409, EXPIRED_TEXT if row.status == EXPIRED else DECIDED_TEXT)
    envelope = _envelope(row)
    if envelope is None or not _intact(row):
        logger.warning("connector confirmation %s: its stored request no longer has its "
                       "digest; refused", cid)
        raise ConfirmationRefused(409, CHANGED_TEXT)
    if not isinstance(digest, str) or not hmac.compare_digest(
            digest.encode("utf-8"), row.digest.encode("utf-8")):
        raise ConfirmationRefused(409, CHANGED_TEXT)
    stored_digest, action, connector_id = row.digest, row.action, row.connector_id
    args = envelope["args"]

    if decision == "decline":
        await db.rollback()  # end the read; the write starts its own transaction
        if not await _close(db, cid, DECLINED, "declined", only_unexpired=True):
            raise await _lost(db, principal=principal, conversation_id=conversation_id,
                              confirmation_id=cid)
        logger.info("connector confirmation %s declined by %s", cid, principal)
        return await get_card(db, principal=principal, conversation_id=conversation_id,
                              confirmation_id=cid)

    try:
        _render(envelope["type"], action, args)
    except Exception as exc:  # noqa: BLE001 - never confirm a card that does not show
        logger.warning("connector confirmation %s: its card does not render (%s); refused",
                       cid, type(exc).__name__)
        raise ConfirmationRefused(409, CHANGED_TEXT) from None
    refusal, entry, _config = await _check_entry(
        db, principal=principal, connector_id=connector_id, type_=envelope["type"],
        action=action, args=args, advanced=advanced)
    slug = entry.slug if entry is not None else ""
    await db.rollback()
    if refusal:
        if not await _close(db, cid, FAILED, refusal, only_unexpired=True):
            raise await _lost(db, principal=principal, conversation_id=conversation_id,
                              confirmation_id=cid)
        logger.info("connector confirmation %s refused at the decision: connector %s, "
                    "action %s, principal %s, outcome %s", cid, slug, action, principal,
                    refusal)
        raise ConfirmationRefused(409, UNAVAILABLE_TEXT)
    if not await _claim(db, cid, stored_digest):
        raise await _lost(db, principal=principal, conversation_id=conversation_id,
                          confirmation_id=cid)
    logger.info("connector confirmation %s confirmed: connector %s, action %s, principal %s",
                cid, slug, action, principal)
    # Its own task, created here so it copies this request's context (the
    # deciding user's token); shielded, so a client that goes away does not
    # cancel the send.
    task = asyncio.create_task(_execute(
        confirmation_id=cid, principal=principal, conversation_id=conversation_id,
        connector_id=connector_id, type_=envelope["type"], action=action,
        args_json=_stored_args_json(envelope), advanced=advanced))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    await asyncio.shield(task)
    return await get_card(db, principal=principal, conversation_id=conversation_id,
                          confirmation_id=cid)


def _stored_args_json(envelope: dict[str, Any]) -> str:
    # Handed to the task as text and parsed there: the executor gets its own
    # copy of exactly the stored arguments, nothing shared with this request.
    return json.dumps(envelope["args"], ensure_ascii=False)


# ---------------------------------------------------------------------------
# Executing
# ---------------------------------------------------------------------------
_CONTROL = {"Cc", "Cf", "Cs", "Co", "Cn"}


def _cut(text: str) -> str:
    kept = "".join(ch for ch in text
                   if ch in "\n\t" or unicodedata.category(ch) not in _CONTROL)
    return kept if len(kept) <= RESULT_MAX else kept[:RESULT_MAX] + CUT_MARK


def _read_answer(answer: Any) -> tuple[str, str, str | None]:
    """``(status, code, result text)`` of an executor's answer; anything
    outside the closed codes is unknown, never a success or a "not sent"."""
    if not isinstance(answer, dict):
        return UNKNOWN, UNKNOWN_OUTCOME, None
    result = answer.get("result")
    text = _cut(result) if isinstance(result, str) and result else None
    code = answer.get("outcome")
    if code in SUCCESS_OUTCOMES:
        return DONE, code, text
    if code in FAILURE_OUTCOMES:
        return FAILED, code, text
    return UNKNOWN, UNKNOWN_OUTCOME, text


async def _record(confirmation_id: str, status: str, code: str, result: str | None) -> None:
    """``sending -> status``; never raises."""
    try:
        async with SessionLocal() as db:
            done = await db.execute(
                update(ChatConfirmation)
                .where(ChatConfirmation.id == confirmation_id,
                       ChatConfirmation.status == SENDING)
                .values(status=status, outcome_code=code, result_text=result)
                .execution_options(synchronize_session=False))
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - the startup sweep closes the row
        logger.error("connector confirmation %s: its outcome could not be recorded (%s)",
                     confirmation_id, type(exc).__name__)
        return
    if done.rowcount != 1:
        logger.warning("connector confirmation %s: no longer sending when its outcome came",
                       confirmation_id)
        return
    logger.info("connector confirmation %s: %s (%s)", confirmation_id, status, code)


def _token_owner() -> str | None:
    from agents.connectors import signin  # signin imports this module's outcomes

    return signin.token_owner()


async def _execute(
    *, confirmation_id: str, principal: str, conversation_id: str, connector_id: str,
    type_: str, action: str, args_json: str, advanced: bool,
) -> None:
    """Send one claimed request, once, and record its outcome."""
    args = json.loads(args_json)
    try:
        async with SessionLocal() as db:
            refusal, entry, config = await _check_entry(
                db, principal=principal, connector_id=connector_id, type_=type_,
                action=action, args=args, advanced=advanced)
            slug = entry.slug if entry is not None else ""
            key = sign_in_key_of(entry) if entry is not None else None
    except Exception as exc:  # noqa: BLE001 - nothing was sent
        logger.warning("connector confirmation %s: the entry could not be read (%s)",
                       confirmation_id, type(exc).__name__)
        refusal, slug, config, key = "connector_unavailable", "", {}, None
    if refusal:
        logger.info("connector confirmation %s refused before sending: outcome %s",
                    confirmation_id, refusal)
        await _record(confirmation_id, FAILED, refusal, None)
        return
    context = ExecuteContext(principal=principal, conversation_id=conversation_id,
                             confirmation_id=confirmation_id, connector_id=connector_id,
                             slug=slug, type=type_, config=config,
                             owner=_token_owner(), sign_in_key=key)
    status, code, result = UNKNOWN, UNKNOWN_OUTCOME, None
    scope = asyncio.timeout(EXECUTE_SECONDS)
    try:
        async with scope:
            answer = await TYPES[type_].execute(action, args, context)
        status, code, result = _read_answer(answer)
    except asyncio.CancelledError:
        # Shutdown during the call: whether it left is unknown.
        await asyncio.shield(_record(confirmation_id, UNKNOWN, UNKNOWN_OUTCOME, None))
        raise
    except TimeoutError:
        logger.warning("connector confirmation %s: %s; outcome unknown", confirmation_id,
                       "no answer in time" if scope.expired()
                       else "the call raised TimeoutError")
    except Exception as exc:  # noqa: BLE001 - it may have left: unknown, never retried
        logger.warning("connector confirmation %s: the call raised %s; outcome unknown",
                       confirmation_id, type(exc).__name__)
    await _record(confirmation_id, status, code, result)


async def drain(timeout: float | None = None) -> int:
    """Wait for executions in flight (shutdown, tests); how many were still
    running when ``timeout`` passed (their rows stay ``sending``: the next
    start marks them ``unknown``)."""
    try:
        async with asyncio.timeout(timeout):
            while _TASKS:
                await asyncio.gather(*list(_TASKS), return_exceptions=True)
    except TimeoutError:
        pass
    return len(_TASKS)


__all__ = [
    "AWAITING_NOTE", "CHANGED_TEXT", "DECIDED_TEXT", "DECISIONS", "EXPIRED_TEXT",
    "MAX_PENDING", "MAX_PER_TURN", "NOT_FOUND", "OUTCOME_MESSAGES", "TTL",
    "UNAVAILABLE_TEXT", "ConfirmationRefused", "ExecuteContext", "ProposeContext",
    "canonical", "card", "cards_for", "check_owned", "decide", "digest_of", "drain",
    "get_card", "propose",
]
