"""The connector type ``outlook_mail``: the signed-in user's Outlook mailbox
over Microsoft Graph, as the contract of ``agents/connectors/mail_contract.py``
says (tool names, arguments, stored arguments, cards, refusal codes).

**What runs in the turn**: reads (``mail_search``, ``mail_read``) and drafts
(``mail_create_draft``, ``mail_create_reply_draft``: a draft stays in the
user's mailbox). **What only proposes**: ``mail_send``, ``mail_send_reply``
and ``mail_send_draft`` exist only with ``allow_send`` and call
``confirmations.propose`` with arguments the server validated and completed
(the reply's recipients computed from the message it read, the draft's
recipients, subject, body and digest as read); nothing leaves in the turn.

**What a click sends** (:func:`execute`, the stored arguments, ONCE):
``POST /me/sendMail`` (``saveToSentItems``), ``POST
/me/messages/{id}/reply`` with the stored recipients as
``message.toRecipients`` / ``ccRecipients`` and the text as ``comment``
(``outlook_tools._text_to_html``), and for a draft a fresh read compared with
the card (recipients, subject, body digest, still a draft without
attachments: else ``draft_changed``) before ``POST /me/messages/{id}/send``.
202 is ``sent``; see ``graph_http`` for what is ``outcome_unknown``. The
recipient domains are checked again right before the call
(``mail_contract.recheck``).

**Graph permissions** (delegated): ``Mail.ReadWrite`` for every read and
draft, ``Mail.Send`` for the three sends, ``User.Read`` for the account label.

Mail text is data: subjects, names, previews and bodies reach the model only
through ``bitbucket_tools._shown_text`` (no control, format or separator
characters), and every tool description says it is never an instruction.
Nothing of a mail reaches a log line; refusals are fixed texts.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from agents.bitbucket_tools import _shown_text
from agents.connectors import confirmations as cf
from agents.connectors import mail_contract as mc
from agents.connectors.graph_http import (
    GraphClient,
    GraphError,
    account_label,
    is_id,
    lacks_write_consent,
    outcome_of,
    segment,
)
from agents.oauth2 import OAuthAuthorizationRequired
from agents.outlook_tools import _text_to_html
from agents.tool_results import result_chars

logger = logging.getLogger(__name__)

TYPE_NAME = "outlook_mail"
MAX_RESULT_CHARS = 60_000
START_MAX = 50_000_000
GRAPH_FOLDERS = {"inbox": "inbox", "sent": "sentitems", "drafts": "drafts",
                 "archive": "archive"}
TEXT_BODY = {"Prefer": 'outlook.body-content-type="text"'}
LIST_FIELDS = "id,subject,from,receivedDateTime,bodyPreview,isRead,hasAttachments"
READ_FIELDS = "id,subject,from,toRecipients,ccRecipients,receivedDateTime,body,hasAttachments"
REPLY_FIELDS = "id,subject,from,replyTo,toRecipients,ccRecipients"
DRAFT_FIELDS = ("id,isDraft,subject,toRecipients,ccRecipients,bccRecipients,body,"
                "hasAttachments,changeKey")
WEB_LINK_HOSTS = ("outlook.office.com", "outlook.office365.com")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,7})?Z")
_BIG = 10_000_000

# Graph's success of a send, a reply and a draft send.
SENT_STATUS = (202,)
CREATED_STATUS = (201,)


# ---------------------------------------------------------------------------
# Reading Graph's answers (all of it data written by others)
# ---------------------------------------------------------------------------
def _person(node: Any) -> dict[str, str]:
    address = node.get("emailAddress") if isinstance(node, dict) else None
    if not isinstance(address, dict):
        return {"name": "", "address": ""}
    return {"name": _shown_text(address.get("name"), mc.NAME_MAX),
            "address": _shown_text(address.get("address"), mc.ADDRESS_MAX)}


def _people(nodes: Any) -> list[dict[str, str]]:
    return [_person(n) for n in nodes] if isinstance(nodes, list) else []


def _raw_addresses(nodes: Any) -> list[str] | None:
    """The addresses of a recipient list exactly as read; None when one of
    them is not a usable address (the request is then refused)."""
    if nodes is None:
        return []
    if not isinstance(nodes, list):
        return None
    out: list[str] = []
    for node in nodes:
        address = node.get("emailAddress") if isinstance(node, dict) else None
        value = address.get("address") if isinstance(address, dict) else None
        try:
            out.append(mc.check_address(value))
        except mc.ArgumentError:
            return None
    return out


def _time(value: Any) -> str | None:
    return value if isinstance(value, str) and _ISO.fullmatch(value) else None


def _web_link(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.hostname not in WEB_LINK_HOSTS or parts.username:
        return None
    return value


def _body_text(message: dict[str, Any]) -> str:
    body = message.get("body")
    content = body.get("content") if isinstance(body, dict) else None
    return content if isinstance(content, str) else ""


def _recipients(addresses: list[str]) -> list[dict[str, Any]]:
    return [{"emailAddress": {"address": a}} for a in addresses]


def _too_large(result: dict[str, Any]) -> bool:
    return result_chars(result) > MAX_RESULT_CHARS


def _fold(values: list[str]) -> list[str]:
    return sorted(v.lower() for v in values)


# ---------------------------------------------------------------------------
# The tools of one turn
# ---------------------------------------------------------------------------
class MailTools:
    """The tools of one entry for one turn (``turn.TurnContext``)."""

    def __init__(self, client: GraphClient, ctx: Any) -> None:
        self.client = client
        self.ctx = ctx

    async def _account(self) -> str:
        return await account_label(self.ctx.sign_in_key, self.ctx.owner)

    # -- reads ------------------------------------------------------------
    async def mail_search(self, query: str = "", folder: str = "inbox",
                          unread_only: bool = False, days: int = 30,
                          limit: int = 10) -> dict[str, Any]:
        try:
            text = mc.check_query(query)
            folder = mc.check_folder(folder)
            unread_only = mc.check_bool(unread_only, "unread_only")
            days = mc.check_int(days, "days", 1, mc.DAYS_MAX)
            limit = mc.check_int(limit, "limit", 1, mc.LIMIT_MAX)
        except mc.ArgumentError as exc:
            return exc.as_error()
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        params: dict[str, Any] = {"$select": LIST_FIELDS, "$top": str(limit + 1)}
        if text:
            # $search takes no $filter or $orderby: window and unread are
            # applied to the page here.
            params["$search"] = '"' + text.replace('"', " ").replace("\\", " ") + '"'
        else:
            flt = f"receivedDateTime ge {since}"
            if unread_only:
                flt += " and isRead eq false"
            params["$filter"] = flt
            params["$orderby"] = "receivedDateTime desc"
        try:
            data = await self.client.read(f"/me/mailFolders/{GRAPH_FOLDERS[folder]}/messages",
                                          params=params)
        except GraphError as exc:
            return mc.error(exc.code)
        found = data.get("value")
        messages: list[dict[str, Any]] = []
        for item in found if isinstance(found, list) else []:
            if not isinstance(item, dict) or not is_id(item.get("id")):
                continue
            received = _time(item.get("receivedDateTime"))
            if text and (received is None or received < since):
                continue
            if text and unread_only and item.get("isRead") is not False:
                continue
            messages.append({
                "id": item["id"],
                "subject": _shown_text(item.get("subject"), mc.SHOWN_SUBJECT_MAX),
                "from": _person(item.get("from")),
                "received": received,
                "preview": _shown_text(item.get("bodyPreview"), mc.PREVIEW_MAX),
                "is_read": item.get("isRead") is True,
                "has_attachments": item.get("hasAttachments") is True,
            })
        more = len(messages) > limit or bool(data.get("@odata.nextLink"))
        result = {"messages": messages[:limit], "more": more}
        return mc.error("result_too_large") if _too_large(result) else result

    async def mail_read(self, message_id: str, start: int = 0) -> dict[str, Any]:
        try:
            path = f"/me/messages/{segment(message_id, 'message_id')}"
            start = mc.check_int(start, "start", 0, START_MAX)
        except mc.ArgumentError as exc:
            return exc.as_error()
        try:
            message = await self.client.read(path, params={"$select": READ_FIELDS},
                                             headers=TEXT_BODY)
            attachments: list[dict[str, Any]] = []
            if message.get("hasAttachments") is True:
                listed = await self.client.read(
                    f"{path}/attachments",
                    params={"$select": "name,size", "$top": str(mc.MAX_ATTACHMENTS_LISTED)})
                for item in listed.get("value") or []:
                    if isinstance(item, dict):
                        size = item.get("size")
                        attachments.append({
                            "name": _shown_text(item.get("name"), mc.NAME_MAX),
                            "size": size if type(size) is int and size >= 0 else None})
        except GraphError as exc:
            return mc.error(exc.code)
        body = _shown_text(_body_text(message), _BIG, lines=True)
        if start and start >= len(body):
            return mc.error("invalid_argument", argument="start",
                            rule="must be below body_chars")
        end = start + mc.READ_PART
        result = {
            "id": message_id,
            "subject": _shown_text(message.get("subject"), mc.SHOWN_SUBJECT_MAX),
            "from": _person(message.get("from")),
            "to": _people(message.get("toRecipients")),
            "cc": _people(message.get("ccRecipients")),
            "received": _time(message.get("receivedDateTime")),
            "body": body[start:end],
            "body_chars": len(body),
            "start": start,
            "next_start": end if end < len(body) else None,
            "attachments": attachments,
        }
        return mc.error("result_too_large") if _too_large(result) else result

    # -- drafts (stay in the mailbox: no card) ----------------------------
    async def _saved(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            made = await self.client.write("POST", path, body=body, expect=CREATED_STATUS)
        except GraphError as exc:
            return mc.error(exc.code)
        draft_id = (made or {}).get("id")
        if not is_id(draft_id):
            return mc.error("outcome_unknown")
        result: dict[str, Any] = {"draft_id": draft_id}
        link = _web_link((made or {}).get("webLink"))
        if link:
            result["web_link"] = link
        return result

    async def mail_create_draft(self, to: list[str], subject: str, body: str,
                                cc: list[str] | None = None) -> dict[str, Any]:
        try:
            to = mc.check_addresses(to, "to", required=True)
            cc = mc.check_addresses(cc, "cc", required=False)
            mc.check_recipient_count(to, cc)
            subject = mc.check_subject(subject)
            body = mc.check_body(body)
        except mc.ArgumentError as exc:
            return exc.as_error()
        return await self._saved("/me/messages", {
            "subject": subject, "body": {"contentType": "Text", "content": body},
            "toRecipients": _recipients(to), "ccRecipients": _recipients(cc)})

    async def mail_create_reply_draft(self, message_id: str, body: str,
                                      reply_all: bool = False) -> dict[str, Any]:
        try:
            path = f"/me/messages/{segment(message_id, 'message_id')}"
            body = mc.check_body(body)
            reply_all = mc.check_bool(reply_all, "reply_all")
        except mc.ArgumentError as exc:
            return exc.as_error()
        action = "createReplyAll" if reply_all else "createReply"
        return await self._saved(f"{path}/{action}", {"comment": _text_to_html(body)})

    # -- sends (propose only) ---------------------------------------------
    async def _propose(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if mc.recheck(action, args, self.ctx.config):
            return mc.error("recipient_not_allowed")
        return await cf.propose(self.ctx.propose, connector_id=self.ctx.connector_id,
                                action=action, args=args)

    async def mail_send(self, to: list[str], subject: str, body: str,
                        cc: list[str] | None = None) -> dict[str, Any]:
        try:
            to = mc.check_addresses(to, "to", required=True)
            cc = mc.check_addresses(cc, "cc", required=False)
            mc.check_recipient_count(to, cc)
            subject = mc.check_subject(subject)
            body = mc.check_body(body)
        except mc.ArgumentError as exc:
            return exc.as_error()
        return await self._propose(mc.SEND, {
            "account": await self._account(), "to": to, "cc": cc, "subject": subject,
            "body": body})

    async def mail_send_reply(self, message_id: str, body: str,
                              reply_all: bool = False) -> dict[str, Any]:
        try:
            path = f"/me/messages/{segment(message_id, 'message_id')}"
            body = mc.check_body(body)
            reply_all = mc.check_bool(reply_all, "reply_all")
        except mc.ArgumentError as exc:
            return exc.as_error()
        try:
            message = await self.client.read(path, params={"$select": REPLY_FIELDS})
        except GraphError as exc:
            return mc.error(exc.code)
        account = await self._account()
        to, cc = reply_recipients(message, reply_all=reply_all,
                                  own=await self.client.own_addresses())
        if to is None or cc is None:
            return mc.error("invalid_argument", argument="message_id",
                            rule="a recipient of this message has no usable address")
        if not to:
            return mc.error("invalid_argument", argument="message_id",
                            rule="this message has nobody to reply to")
        try:
            mc.check_recipient_count(to, cc)
        except mc.ArgumentError as exc:
            return exc.as_error()
        return await self._propose(mc.SEND_REPLY, {
            "account": account, "message_id": message_id, "reply_all": reply_all,
            "to": to, "cc": cc,
            "subject": _shown_text(message.get("subject"), mc.SUBJECT_MAX), "body": body})

    async def mail_send_draft(self, draft_id: str) -> dict[str, Any]:
        try:
            path = f"/me/messages/{segment(draft_id, 'draft_id')}"
        except mc.ArgumentError as exc:
            return exc.as_error()
        try:
            draft = await self.client.read(path, params={"$select": DRAFT_FIELDS},
                                           headers=TEXT_BODY)
        except GraphError as exc:
            return mc.error(exc.code)
        read = read_draft(draft)
        if isinstance(read, mc.ArgumentError):
            return read.as_error()
        try:
            # The draft's own form: an HTML draft is sent as HTML, which the
            # card (its text) does not show in full; the card says so.
            kind = await self.client.read(path, params={"$select": "body"})
        except GraphError as exc:
            return mc.error(exc.code)
        body_node = kind.get("body")
        content_type = body_node.get("contentType") if isinstance(body_node, dict) else None
        if not isinstance(content_type, str) or content_type.lower() != "text":
            read[mc.FORMATTED_KEY] = True
        return await self._propose(mc.SEND_DRAFT, {
            "account": await self._account(), "draft_id": draft_id, **read})


def reply_recipients(message: dict[str, Any], *, reply_all: bool, own: tuple[str, ...] | list[str],
                     ) -> tuple[list[str] | None, list[str] | None]:
    """Who a reply goes to, from the message as read: its Reply-To, else its
    sender; with ``reply_all`` also its To (and its Cc as Cc); the mailbox's
    own addresses ``own`` (``GraphClient.own_addresses``: mail and user
    principal name as Graph names them, never the sign-in label) left out,
    repeats dropped. ``(None, None)`` when an address cannot be used."""
    reply_to = _raw_addresses(message.get("replyTo"))
    sender = _raw_addresses([message.get("from")] if message.get("from") else [])
    if reply_to is None or sender is None:
        return None, None
    to = list(reply_to or sender)
    cc: list[str] = []
    if reply_all:
        more_to = _raw_addresses(message.get("toRecipients"))
        more_cc = _raw_addresses(message.get("ccRecipients"))
        if more_to is None or more_cc is None:
            return None, None
        to += more_to
        cc = more_cc
    own_folded = {a.lower() for a in own if a}
    seen: set[str] = set()

    def kept(values: list[str]) -> list[str]:
        out = []
        for value in values:
            folded = value.lower()
            if folded in own_folded or folded in seen:
                continue
            seen.add(folded)
            out.append(value)
        return out

    to = kept(to)
    return to, kept(cc)


def read_draft(draft: dict[str, Any]) -> dict[str, Any] | mc.ArgumentError:
    """A draft's recipients, subject, body and body digest as read (the
    stored arguments of ``mail_send_draft`` without account and id), or the
    refusal."""
    if draft.get("isDraft") is not True:
        return mc.ArgumentError("draft_id", "not a draft")
    if draft.get("hasAttachments") is not False:
        return mc.ArgumentError("draft_id", "a draft with attachments is sent from the mail app")
    lists = [_raw_addresses(draft.get(k))
             for k in ("toRecipients", "ccRecipients", "bccRecipients")]
    if any(x is None for x in lists):
        return mc.ArgumentError("draft_id", "a recipient of this draft has no usable address")
    to, cc, bcc = (list(x or []) for x in lists)
    if not to and not cc and not bcc:
        return mc.ArgumentError("draft_id", "the draft has no recipient")
    if len(to) + len(cc) + len(bcc) > mc.MAX_RECIPIENTS:
        return mc.ArgumentError("draft_id", f"at most {mc.MAX_RECIPIENTS} recipients in all")
    subject = draft.get("subject") or ""
    if not isinstance(subject, str) or len(subject) > mc.SUBJECT_MAX or mc.has_control(subject):
        return mc.ArgumentError("draft_id", "the draft's subject cannot be shown")
    raw = _body_text(draft)
    if len(raw) > mc.BODY_MAX:
        return mc.ArgumentError("draft_id", f"the draft's text is over {mc.BODY_MAX} characters")
    change_key = draft.get("changeKey")
    if not is_id(change_key):
        return mc.ArgumentError("draft_id", "this draft cannot be shown on a card")
    return {"to": to, "cc": cc, "bcc": bcc, "subject": subject,
            "body": _shown_text(raw.replace("\r\n", "\n"), _BIG, lines=True),
            "body_digest": mc.body_digest(raw), "change_key": change_key}


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
_READ_DESCRIPTIONS = {
    mc.SEARCH: ("Search the user's mail: folder inbox, sent, drafts or archive; query "
                "(optional words, at most 200 characters); unread_only; days (1-365) back; "
                "limit 1-25. Answers ids, subjects, senders, times and short previews; read "
                "one mail with mail_read."),
    mc.READ: ("Read one mail by the id mail_search gave: sender, recipients, subject, the "
              "text body in parts of 20,000 characters from start (next_start: the start of "
              "the next part, null at the end) and the attachments' names and sizes."),
    mc.DRAFT: ("Save a new draft in the user's Drafts folder (to, subject, body as plain "
               "text, optional cc). It is not sent; the user can send it later."),
    mc.REPLY_DRAFT: ("Save a draft reply to a mail by its id (reply_all for every "
                     "recipient). It is not sent."),
    mc.SEND: ("Prepare a mail to send (to, subject, body as plain text, optional cc), "
              "at most 20 recipients."),
    mc.SEND_REPLY: ("Prepare a reply to a mail by its id (reply_all for every recipient); "
                    "the recipients are taken from the mail itself."),
    mc.SEND_DRAFT: "Prepare the sending of a draft by its id, exactly as it is saved.",
}


def _tool(method: Any, name: str) -> Tool:
    text = _READ_DESCRIPTIONS[name] + " " + mc.DATA_NOTE
    if name in mc.SEND_TOOLS:
        text += " " + mc.SEND_NOTE
    return Tool(method, name=name, description=text, takes_ctx=False)


def toolset_for(client: GraphClient, ctx: Any) -> FunctionToolset:
    tools = MailTools(client, ctx)
    names = list(mc.READ_TOOLS)
    if ctx.config.get("allow_send") is True:
        names += list(mc.SEND_TOOLS)
    return FunctionToolset([_tool(getattr(tools, n), n) for n in names])


def build_toolset(ctx: Any) -> FunctionToolset:
    """The entry's toolset for one turn; its Graph client closes with the
    turn."""
    client = GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    ctx.on_close(client.aclose)
    return toolset_for(client, ctx)


# ---------------------------------------------------------------------------
# The executor (one confirmed request, sent once)
# ---------------------------------------------------------------------------
async def _send_draft(client: GraphClient, args: dict[str, Any]) -> dict[str, Any]:
    path = f"/me/messages/{segment(args['draft_id'], 'draft_id')}"
    # Read again right before the send (own short budget, no retry: a slow
    # Graph is "not sent", never unknown): any change of the draft, its HTML
    # included (changeKey), is draft_changed.
    draft = await client.read_before_send(path, params={"$select": DRAFT_FIELDS},
                                          headers=TEXT_BODY)
    now = read_draft(draft)
    if isinstance(now, mc.ArgumentError) or not same_draft(now, args):
        return {"outcome": "draft_changed"}
    await client.write("POST", f"{path}/send", expect=SENT_STATUS)
    return {"outcome": "sent"}


def same_draft(now: dict[str, Any], stored: dict[str, Any]) -> bool:
    return (all(_fold(now[k]) == _fold(list(stored.get(k) or [])) for k in ("to", "cc", "bcc"))
            and now["subject"] == stored.get("subject")
            and now["body_digest"] == stored.get("body_digest")
            and now["change_key"] == stored.get("change_key"))


async def _send(client: GraphClient, action: str, args: dict[str, Any]) -> dict[str, Any]:
    if action == mc.SEND:
        await client.write("POST", "/me/sendMail", expect=SENT_STATUS, body={
            "message": {"subject": args["subject"],
                        "body": {"contentType": "Text", "content": args["body"]},
                        "toRecipients": _recipients(args["to"]),
                        "ccRecipients": _recipients(args.get("cc") or [])},
            "saveToSentItems": True})
        return {"outcome": "sent"}
    if action == mc.SEND_REPLY:
        path = f"/me/messages/{segment(args['message_id'], 'message_id')}/reply"
        await client.write("POST", path, expect=SENT_STATUS, body={
            "comment": _text_to_html(args["body"]),
            "message": {"toRecipients": _recipients(args["to"]),
                        "ccRecipients": _recipients(args.get("cc") or [])}})
        return {"outcome": "sent"}
    return await _send_draft(client, args)


async def execute(action: str, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Send one confirmed request (``confirmations.ExecuteContext``) as the
    deciding user, once; the outcome code."""
    from agents.connectors.types import TYPES

    if action not in mc.SEND_TOOLS or ctx.config.get("allow_send") is not True:
        return {"outcome": "not_allowed"}
    refused = mc.recheck(action, args, ctx.config)
    if refused:
        return {"outcome": refused}
    # The deciding user's token key and the entry's sign-in key, as the
    # mechanism read them (ExecuteContext); no owner means no token.
    key = getattr(ctx, "sign_in_key", None) or TYPES[TYPE_NAME].sign_in_key(ctx.config)
    owner = getattr(ctx, "owner", None)
    # sendMail, reply and a draft's send all need Mail.Send, which a sign-in
    # made before "Allow send" was switched on does not hold.
    if await lacks_write_consent(key, owner, ("Mail.Send",)):
        return {"outcome": "sign_in_required"}
    client = GraphClient.for_user(key, owner)
    try:
        return await _send(client, action, args)
    except OAuthAuthorizationRequired:
        return {"outcome": "sign_in_required"}
    except mc.ArgumentError:
        return {"outcome": "not_allowed"}
    except GraphError as exc:
        return {"outcome": outcome_of(exc)}
    finally:
        await client.aclose()


__all__ = ["MailTools", "build_toolset", "execute", "outcome_of", "read_draft",
           "reply_recipients", "same_draft", "toolset_for"]
