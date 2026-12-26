"""The cards of a confirmation (``agents.connectors.confirmations``): the
outcome vocabulary, reading a stored request, and the card the user sees.

The card is a pure function of the stored row: title, fields and body from
the type's ``card`` over the stored arguments, never from model text; the
``action`` from the closed list the types declare (:data:`CARD_ACTIONS`); the
connector's ``kind`` from the stored entry; the ``account`` only for an entry
that acts as the user (the type's, else the label of the caller's own sign-in
to the entry), never on a shared one. Split out of ``confirmations.py``,
which re-exports every name defined here; this module imports nothing of it.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agents.connectors import activity as ca
from agents.connectors import files_contract, teams_contract
from agents.connectors.store import config_of, sign_in_key_of
from agents.connectors.types import CARD_ACTIONS, KINDS, MCP_RUN_ACTION, TYPES
from agents.db import ChatConfirmation, Connector, McpOAuthToken, as_utc

logger = logging.getLogger("agents.connectors.confirmations")

PENDING, SENDING, DONE, DECLINED, EXPIRED, FAILED, UNKNOWN = (
    "pending", "sending", "done", "declined", "expired", "failed", "unknown")
STATUSES = (PENDING, SENDING, DONE, DECLINED, EXPIRED, FAILED, UNKNOWN)
DECIDED_STATUSES = (DONE, DECLINED, EXPIRED, FAILED, UNKNOWN)
DECISIONS = ("confirm", "decline")

# The closed outcome codes of an execution (the plan's list; 2.67.0 adds
# ``posted`` (Teams) and ``uploaded`` (SharePoint), ``name_taken`` and
# ``file_unavailable`` (an upload)).
SUCCESS_OUTCOMES = frozenset({"sent", "created", "updated", "cancelled", "done", "posted",
                              "uploaded"})
FAILURE_OUTCOMES = frozenset({
    "not_allowed", "connector_unavailable", "disconnected", "sign_in_required",
    "recipient_not_allowed", "draft_changed", "event_changed", "not_found", "forbidden",
    "throttled", "provider_error",
    # the tool ran and itself reported an error (an MCP result with isError):
    # final, never repeated; it may have done part of its work
    "tool_error",
    "name_taken", "file_unavailable",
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
    "posted": "Posted.",
    "uploaded": "Uploaded.",
    # One source with the tools' refusals and the stored history.
    "name_taken": ca.ERROR_MESSAGES["name_taken"],
    "file_unavailable": ca.ERROR_MESSAGES["file_unavailable"],
    UNKNOWN_OUTCOME: "The outcome is unknown: check before you try again.",
}
# A declined request in the words of its action ("declined" above is the
# text of a mail and of an action its type does not declare).
DECLINED_MESSAGES: dict[str, str] = {
    "calendar_create_event": "Not created: you chose not to create the meeting.",
    "calendar_update_event": "Not changed: you chose not to change the meeting.",
    "calendar_cancel_event": "Not cancelled: you kept the meeting.",
    MCP_RUN_ACTION: "Not run: you chose not to run it.",
    teams_contract.POST: "Not posted: you chose not to post it.",
    teams_contract.REPLY: "Not posted: you chose not to post it.",
    # teams_contract.SEND_CHAT keeps the mail's "Not sent" text.
    files_contract.UPLOAD: "Not uploaded: you chose not to upload it.",
}

# The card title by action (a type may give its own; this is the fallback).
TITLES = {
    "mail_send": "Send mail",
    "mail_send_reply": "Send reply",
    "mail_send_draft": "Send draft",
    "calendar_create_event": "Create meeting",
    "calendar_update_event": "Change meeting",
    "calendar_cancel_event": "Cancel meeting",
    **teams_contract.TITLES,
    **files_contract.TITLES,
}
REMOVED_CONNECTOR_NAME = "Removed connector"
# The card's ``action`` is one of ``CARD_ACTIONS`` (each type declares its
# part); a stored action its type does not declare is shown as this, and is
# never confirmed (the decision refuses it).
UNKNOWN_ACTION = "unknown"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    utc = as_utc(value)
    return None if utc is None else utc.isoformat().replace("+00:00", "Z")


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
        value = kind_type.kind(config_of(connector))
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
    if code == "declined" and action in DECLINED_MESSAGES:
        outcome = {"code": code, "message": DECLINED_MESSAGES[action]}
    elif code:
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


__all__ = [
    "CARD_ACTIONS", "DECIDED_STATUSES", "DECISIONS", "DECLINED", "DECLINED_MESSAGES", "DONE",
    "EXPIRED", "FAILED",
    "FAILURE_OUTCOMES", "NO_ACCOUNT_KINDS", "OUTCOME_MESSAGES", "PENDING",
    "REMOVED_CONNECTOR_NAME", "SENDING", "STATUSES", "SUCCESS_OUTCOMES", "TITLES", "UNKNOWN",
    "UNKNOWN_ACTION", "UNKNOWN_OUTCOME", "card", "default_title",
]
