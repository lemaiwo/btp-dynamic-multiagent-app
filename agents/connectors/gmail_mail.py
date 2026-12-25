"""The ``gmail`` connector type: the user's own Gmail mailbox over the Gmail
REST API (design 2026-12-23, plan Task 9).

The tool names, arguments, answers, stored arguments and the card are the
mail contract of ``agents/connectors/mail_contract.py``, the same for
``outlook_mail``: the model and the web chat do not care which mailbox it is.
This module implements them against Gmail.

**Identity.** Every call is the signed-in user's own (``users/me``), through
``agents.oauth2.PerUserOAuth2Auth`` on the entry's sign-in key
(``connector:google:...``), which reads the token of ``current_principal``
(the raw principal, ``signin.token_owner()``). No token: the auth raises
``OAuthAuthorizationRequired`` (the turn turns it into the sign-in part; the
executor answers ``sign_in_required``). Never an application credential,
never another user's token.

**Endpoints and the OAuth scope each needs** (``gmail.readonly`` and
``gmail.compose`` are what the type's sign-in asks for):

========================  ==============================================  ==================
tool / step               Gmail API call                                  scope
========================  ==============================================  ==================
mail_search               ``GET users/me/messages?q=&maxResults=``        gmail.readonly
                          (folder ``drafts``: ``GET users/me/drafts``),
                          then ``GET users/me/messages/{id}?format=
                          metadata`` per message
mail_read                 ``GET users/me/messages/{id}?format=full``      gmail.readonly
                          (a draft id: ``GET users/me/drafts/{id}``)
mail_create_draft         ``POST users/me/drafts``                        gmail.compose
mail_create_reply_draft   ``GET users/me/messages/{id}?format=metadata``, gmail.readonly,
                          ``GET users/me/profile``, ``POST users/me/      gmail.compose
                          drafts`` (with ``threadId``)
mail_send (proposes)      no Gmail call at the turn                       (none)
mail_send_reply (prop.)   ``GET users/me/messages/{id}?format=metadata``, gmail.readonly
                          ``GET users/me/profile``
mail_send_draft (prop.)   ``GET users/me/drafts/{id}?format=full`` and    gmail.readonly
                          ``?format=raw``
execute mail_send,        ``POST users/me/messages/send`` (``raw``;       gmail.compose
mail_send_reply           a reply with ``threadId``)
execute mail_send_draft   ``GET users/me/drafts/{id}?format=raw`` then    gmail.readonly,
                          ``POST users/me/drafts/send``                   gmail.compose
========================  ==============================================  ==================

**Nothing leaves in the turn.** The three send tools exist only with
``allow_send`` exactly true; they read what the server needs (the reply's
recipients from the message, the draft's content), check it and propose a
confirmation (``confirmations.propose``). The executor (:func:`execute`)
sends the STORED arguments once, after the click: a reply's recipients are
those the card showed; a draft is read again and must be the version the
card was made from: its message id (Gmail renews it at every change) and the
SHA-256 of its raw RFC 822 form (``raw_digest``: every part, HTML and hidden
content included; the card shows text only and says so for a draft with an
HTML part, ``mail_contract.FORMATTED_KEY``), else ``draft_changed``. A
To / Cc / Bcc header the address parser cannot fully account for is refused
(:func:`_addresses`), never read as fewer recipients. ``recipient_domains`` is checked
at the proposal, at the click (``mail_contract.recheck``) and right before
the call. A 5xx, a timeout, a lost connection or an odd answer once the
request may have left is ``outcome_unknown``: never repeated, never a
success. Only reads repeat a 429 (at most :data:`READ_RETRIES` times, after
``Retry-After``, capped); a 429 of a write is ``throttled``.

**Headers** are built with the standard library's ``email`` package; an
address is ``local@domain`` only, a subject one line, ``In-Reply-To`` and
``References`` message ids of printable ASCII: a value holding CR, LF or a
control character is refused before anything is built.

**Privacy.** Mail content is personal data: no Gmail text, subject, address
or body in a log line, an error, a preview or an activity line (the type's
activity declaration, ``mail_contract.ACTIVITY``, keeps of a return only a
fixed line and the ids, and drops ``body``, ``query``, ``to``, ``cc``,
``subject`` from stored arguments). Every refusal is ``{"error": {code,
message}}`` with a fixed text (``mail_contract.error``); the HTTP layer is
``agents/connectors/gmail_http.py`` (the body of an error status is never
read, but for a 403's rate-limit reason); answers are streamed up to 4 MB; one 30 s
deadline per call; no redirect followed; ids are checked against
:data:`ID_RE` and sent as one percent-encoded path segment; httpx's request
line (it carries the search text) is kept out of the log by the request-line
filter of ``agents/bitbucket_tools.py``. Mail text reaches the model as data,
with control and format characters removed; the tool descriptions say so.
Turning a body into that text (HTML converted up to :data:`HTML_MAX_CHARS`)
runs in a worker thread.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import re
from collections.abc import Awaitable
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import getaddresses
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote

from pydantic_ai.toolsets import FunctionToolset

from agents import bitbucket_tools as bb
from agents.connectors import confirmations as cf
from agents.connectors import gmail_http as gh
from agents.connectors import mail_contract as mc
from agents.connectors import signin
from agents.connectors.gmail_http import ME, READ_RETRIES, GmailError, GmailHttp
from agents.connectors.graph_http import account_label
from agents.gmail_tools import _decode, _headers
from agents.oauth2 import OAuthAuthorizationRequired, find_oauth_spec
from agents.tool_results import result_chars

logger = logging.getLogger(__name__)

# The executor's draft re-read: short, so read plus send stay inside the
# confirmation's own 60 s deadline.
RECHECK_TIMEOUT_SECONDS = 15.0
RESULT_MAX = 60_000
START_MAX = 10_000_000
MAX_PART_DEPTH = 20
MAX_ADDRESSES_SHOWN = 100
MAX_REFERENCES = 20

# Gmail message and thread ids are hex; a draft id is ``r`` plus digits
# (``r-123...`` or ``r123...``). One form for all, never anything that needs
# quoting.
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
DRAFT_ID_RE = re.compile(r"r-?[0-9]{1,40}")
# A message id header: ``<...>`` of printable ASCII without ``<``, ``>``.
MSGID_RE = re.compile(r"<[\x21-\x3b\x3d\x3f-\x7e]{1,250}>")
_EPOCH_MS_RE = re.compile(r"[0-9]{1,15}")
_BLANK_RUN = re.compile(r"\n{3,}")
_SPACE_RUN = re.compile(r"[ \t]+")

FOLDER_QUERY = {
    "inbox": "in:inbox",
    "sent": "in:sent",
    "drafts": "in:drafts",
    "archive": "-in:inbox -in:sent -in:drafts -in:chats",
}

# A failed read or a refused write maps to these execution outcomes
# (``confirmations.FAILURE_OUTCOMES``); anything else is provider_error.
_OUTCOME_OF = {"forbidden": "forbidden", "not_found": "not_found", "throttled": "throttled",
               "sign_in_required": "sign_in_required"}

# The rule texts outlook_mail answers for the same cases (graph_mail.py).
ATTACHMENT_RULE = "a draft with attachments is sent from the mail app"
NO_ADDRESS_RULE = "a recipient of this message has no usable address"
NOBODY_RULE = "this message has nobody to reply to"
DRAFT_ADDRESS_RULE = "a recipient of this draft has no usable address"
DRAFT_MOVED_RULE = "the draft changed while it was read; try again"

# HTML of a body is converted to text up to this many characters; the rest is
# named by a fixed line (the conversion is CPU work, run in a worker thread).
HTML_MAX_CHARS = 1_000_000
HTML_CUT_NOTE = "[The rest of this formatted message was not converted to text.]"


def _segment(value: str) -> str:
    """An id as one path segment (``ID_RE`` already holds no reserved
    character; quoting is the second line)."""
    return quote(value, safe="")


def _check_id(value: Any, argument: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise mc.ArgumentError(argument, "must be an id as a tool answered it")
    return value


# ---------------------------------------------------------------------------
# Reading a Gmail message
# ---------------------------------------------------------------------------
def _shown(value: Any, limit: int, *, lines: bool = False) -> str:
    """Text of a mail as the model gets it: control and format characters
    removed, cut (``bitbucket_tools._shown_text``)."""
    if lines and isinstance(value, str):
        value = value.replace("\r\n", "\n").replace("\r", "\n")
    return bb._shown_text(value, limit, lines=lines)


def _received(message: dict[str, Any]) -> str:
    value = str(message.get("internalDate") or "")
    if not _EPOCH_MS_RE.fullmatch(value):
        return ""
    try:
        moment = datetime.fromtimestamp(int(value) / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _people(header: str) -> list[dict[str, str]]:
    """``{name, address}`` of every address of a header, as data."""
    out: list[dict[str, str]] = []
    for name, address in getaddresses([header or ""]):
        if not address:
            continue
        out.append({"name": _shown(name, mc.NAME_MAX),
                    "address": _shown(address, mc.ADDRESS_MAX)})
        if len(out) >= MAX_ADDRESSES_SHOWN:
            break
    return out


def _person(header: str) -> dict[str, str]:
    found = _people(header)
    return found[0] if found else {"name": "", "address": ""}


def _addresses(header: str, argument: str, rule: str = NO_ADDRESS_RULE) -> list[str]:
    """The plain addresses of a header, each checked as an address the
    server may send to. Fails closed: a non-empty header that the parser
    reads as nothing, as an empty entry (``a@x; b@y``, an empty group, a
    malformed entry), or as fewer addresses than it holds ``@`` signs (a
    quoted ``@`` in a display name included) is refused (``argument`` and the
    fixed ``rule``), never read as fewer recipients than Gmail sends to."""
    text = (header or "").strip()
    if not text:
        return []
    pairs = getaddresses([text])
    if not pairs or any(not address for _name, address in pairs) \
            or text.count("@") != len(pairs):
        raise mc.ArgumentError(argument, rule)
    out: list[str] = []
    for _name, address in pairs:
        try:
            out.append(mc.check_address(address, argument))
        except mc.ArgumentError:
            raise mc.ArgumentError(argument, rule) from None
    return out


def _single_headers(payload: dict[str, Any], names: tuple[str, ...], argument: str,
                    rule: str) -> None:
    """Refuse a payload that holds one of the recipient headers ``names``
    (lower case) more than once: ``gmail_tools._headers`` keeps the last of
    two, so the card and the domain check would miss the first while Gmail
    may send to both."""
    seen: set[str] = set()
    for header in payload.get("headers") or []:
        name = str(header.get("name", "")).lower() if isinstance(header, dict) else ""
        if name in names:
            if name in seen:
                raise mc.ArgumentError(argument, rule)
            seen.add(name)


def _dedupe(values: list[str], *, minus: set[str] | None = None) -> list[str]:
    seen = set(minus or ())
    out: list[str] = []
    for value in values:
        if value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
    return out


class _Text(HTMLParser):
    """HTML of a mail body as plain text: blocks and ``<br>`` become line
    breaks, scripts and styles go, entities are decoded."""

    _SKIP = frozenset({"script", "style", "head", "title"})
    _BREAK = frozenset({"br", "p", "div", "li", "tr", "table", "blockquote",
                        "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self.skip += 1
        elif tag in self._BREAK:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self._BREAK:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.out.append(data)


def html_text(markup: str) -> str:
    """At most :data:`HTML_MAX_CHARS` of ``markup`` as text, then
    :data:`HTML_CUT_NOTE` when there was more. CPU work: call it in a worker
    thread (:func:`readable_body`, :meth:`GmailMailbox.draft_view`)."""
    cut = len(markup) > HTML_MAX_CHARS
    parser = _Text()
    try:
        parser.feed(markup[:HTML_MAX_CHARS])
        parser.close()
    except Exception:  # noqa: BLE001 - a malformed body is read as far as it goes
        logger.warning("gmail connector: an HTML body could not be read to its end")
    lines = (_SPACE_RUN.sub(" ", line).strip() for line in "".join(parser.out).split("\n"))
    text = _BLANK_RUN.sub("\n\n", "\n".join(lines)).strip()
    return f"{text}\n\n{HTML_CUT_NOTE}" if cut else text


def _find_part(payload: dict[str, Any], mime: str, depth: int = 0) -> dict[str, Any] | None:
    """The first body part of type ``mime`` that is no attachment."""
    if depth > MAX_PART_DEPTH or not isinstance(payload, dict):
        return None
    if payload.get("mimeType") == mime and not payload.get("filename"):
        return payload
    for part in payload.get("parts") or []:
        found = _find_part(part, mime, depth + 1)
        if found is not None:
            return found
    return None


def body_text(payload: dict[str, Any]) -> str:
    """The body as text: the plain part, else the HTML part converted;
    line breaks as line feeds."""
    part = _find_part(payload, "text/plain")
    if part is not None:
        text = _decode((part.get("body") or {}).get("data"))
    else:
        part = _find_part(payload, "text/html")
        text = html_text(_decode((part.get("body") or {}).get("data"))) if part else ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def readable_body(payload: dict[str, Any]) -> str:
    """The body as the model reads it (:func:`body_text`, then control and
    format characters removed): CPU work on up to 4 MB, run in a worker
    thread."""
    whole = body_text(payload)
    return _shown(whole, len(whole) + 1, lines=True)


def has_html(payload: dict[str, Any]) -> bool:
    """Whether the message has an HTML body part (sent as it is, while a card
    shows text only)."""
    return _find_part(payload, "text/html") is not None


def raw_digest(raw: Any) -> str:
    """SHA-256 hex of a message's raw RFC 822 bytes (Gmail's base64url
    ``raw``); ``""`` when there is none."""
    if not isinstance(raw, str) or not raw:
        return ""
    try:
        data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except (ValueError, TypeError):
        return ""
    return hashlib.sha256(data).hexdigest()


def _attachments(payload: dict[str, Any], depth: int = 0,
                 out: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    found = [] if out is None else out
    if depth > MAX_PART_DEPTH or not isinstance(payload, dict):
        return found
    if payload.get("filename"):
        size = (payload.get("body") or {}).get("size")
        found.append({"name": _shown(payload.get("filename"), mc.NAME_MAX),
                      "size": size if type(size) is int and size >= 0 else None})
    for part in payload.get("parts") or []:
        _attachments(part, depth + 1, found)
    return found


def _summary(message: dict[str, Any], item_id: str) -> dict[str, Any]:
    payload = message.get("payload") or {}
    head = _headers(payload)
    labels = message.get("labelIds") or []
    return {
        "id": item_id,
        "subject": _shown(head.get("subject", ""), mc.SHOWN_SUBJECT_MAX),
        "from": _person(head.get("from", "")),
        "received": _received(message),
        "preview": _shown(html.unescape(str(message.get("snippet") or "")), mc.PREVIEW_MAX),
        "is_read": "UNREAD" not in labels,
        # Gmail's metadata answer has no attachment flag: a mixed multipart
        # is the sign of one (a heuristic; mail_read lists them for sure).
        "has_attachments": payload.get("mimeType") == "multipart/mixed",
    }


def _clean_subject(value: str) -> str:
    """A subject read from Gmail as one line the contract allows."""
    return _shown(value, mc.SUBJECT_MAX).strip()


def reply_subject(subject: str) -> str:
    text = subject if subject.lower().startswith("re:") else f"Re: {subject}".rstrip()
    return text[:mc.SUBJECT_MAX]


# ---------------------------------------------------------------------------
# Building a message
# ---------------------------------------------------------------------------
def _safe_header(value: str) -> str:
    if not isinstance(value, str) or mc.has_control(value):
        raise ValueError("header")
    return value


def build_raw(*, to: list[str], cc: list[str], subject: str, body: str,
              in_reply_to: str = "", references: str = "") -> str:
    """Gmail's base64url ``raw`` of a plain text mail; ``ValueError`` for a
    header value that is not safe (checked again here, whatever the caller
    checked)."""
    for address in [*to, *cc]:
        mc.check_address(address)
    if in_reply_to and not MSGID_RE.fullmatch(in_reply_to):
        raise ValueError("in_reply_to")
    if references and not all(MSGID_RE.fullmatch(r) for r in references.split(" ")):
        raise ValueError("references")
    message = EmailMessage()
    message["To"] = _safe_header(", ".join(to))
    if cc:
        message["Cc"] = _safe_header(", ".join(cc))
    message["Subject"] = _safe_header(subject)
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = references or in_reply_to
    message.set_content(body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


def _references(head: dict[str, str]) -> tuple[str, str]:
    """``In-Reply-To`` and ``References`` of a reply to a message with these
    headers: only message ids of the safe form, at most the last 20."""
    parent = head.get("message-id", "").strip()
    if not MSGID_RE.fullmatch(parent):
        return "", ""
    chain = [r for r in head.get("references", "").split() if MSGID_RE.fullmatch(r)]
    chain = [r for r in chain if r != parent][-(MAX_REFERENCES - 1):]
    return parent, " ".join([*chain, parent])


# ---------------------------------------------------------------------------
# The mailbox of one user
# ---------------------------------------------------------------------------
class GmailMailbox:
    """The reads and the proposals of one entry for one turn."""

    def __init__(self, http: GmailHttp) -> None:
        self.http = http
        self._own: str | None = None

    async def own_address(self) -> str:
        if self._own is None:
            profile = await self.http.call("GET", f"{ME}/profile", retries=READ_RETRIES)
            address = profile.get("emailAddress")
            self._own = address.lower() if isinstance(address, str) else ""
        return self._own

    async def message(self, message_id: str, fmt: str, *,
                      headers: tuple[str, ...] = ()) -> tuple[dict[str, Any], str]:
        """A message (or, for a draft id, the draft's message) and its id."""
        if DRAFT_ID_RE.fullmatch(message_id):
            draft = await self.http.call("GET", f"{ME}/drafts/{_segment(message_id)}",
                                         params={"format": fmt}, retries=READ_RETRIES)
            message = draft.get("message")
            if not isinstance(message, dict):
                raise GmailError("provider_error")
            return message, message_id
        params: dict[str, Any] = {"format": fmt}
        if headers:
            params["metadataHeaders"] = list(headers)
        message = await self.http.call("GET", f"{ME}/messages/{_segment(message_id)}",
                                       params=params, retries=READ_RETRIES)
        return message, message_id

    async def search(self, *, query: str, folder: str, unread_only: bool, days: int,
                     limit: int) -> dict[str, Any]:
        parts = [FOLDER_QUERY[folder], f"newer_than:{days}d"]
        if unread_only:
            parts.append("is:unread")
        if query:
            parts.append(query)
        params = {"q": " ".join(parts), "maxResults": limit}
        stubs: list[tuple[str, str]] = []  # (item id, message id)
        if folder == "drafts":
            listing = await self.http.call("GET", f"{ME}/drafts", params=params,
                                           retries=READ_RETRIES)
            for draft in listing.get("drafts") or []:
                message = draft.get("message") if isinstance(draft, dict) else None
                if isinstance(message, dict):
                    stubs.append((str(draft.get("id") or ""), str(message.get("id") or "")))
        else:
            listing = await self.http.call("GET", f"{ME}/messages", params=params,
                                           retries=READ_RETRIES)
            for stub in listing.get("messages") or []:
                if isinstance(stub, dict):
                    stubs.append((str(stub.get("id") or ""), str(stub.get("id") or "")))
        rows = []
        for item_id, message_id in stubs[:limit]:
            if not ID_RE.fullmatch(item_id) or not ID_RE.fullmatch(message_id):
                continue
            meta = await self.http.call(
                "GET", f"{ME}/messages/{_segment(message_id)}",
                params={"format": "metadata", "metadataHeaders": ["From", "Subject"]},
                retries=READ_RETRIES)
            rows.append(_summary(meta, item_id))
        more = bool(listing.get("nextPageToken")) or len(stubs) > limit
        return {"messages": rows, "more": more}

    async def read(self, message_id: str, start: int) -> dict[str, Any]:
        message, item_id = await self.message(message_id, "full")
        payload = message.get("payload") or {}
        head = _headers(payload)
        text = await asyncio.to_thread(readable_body, payload)
        if start and start >= len(text):
            raise mc.ArgumentError("start", "must be below body_chars")
        part = text[start:start + mc.READ_PART]
        end = start + len(part)
        return {
            "id": item_id,
            "subject": _shown(head.get("subject", ""), mc.SHOWN_SUBJECT_MAX),
            "from": _person(head.get("from", "")),
            "to": _people(head.get("to", "")),
            "cc": _people(head.get("cc", "")),
            "received": _received(message),
            "body": part,
            "body_chars": len(text),
            "start": start,
            "next_start": end if end < len(text) else None,
            "attachments": _attachments(payload)[:mc.MAX_ATTACHMENTS_LISTED],
        }

    async def reply_plan(self, message_id: str, reply_all: bool) -> dict[str, Any]:
        """What a reply to ``message_id`` sends, read by the server: the
        recipients, the original subject, the thread and the reference
        headers. Never what the model said."""
        message, _ = await self.message(
            message_id, "metadata",
            headers=("From", "Reply-To", "To", "Cc", "Subject", "Message-ID", "References"))
        payload = message.get("payload") or {}
        _single_headers(payload, ("from", "reply-to", "to", "cc"), "message_id",
                        NO_ADDRESS_RULE)
        head = _headers(payload)
        own = await self.own_address()
        sender = _addresses(head.get("from", ""), "message_id")
        reply_to = _addresses(head.get("reply-to", ""), "message_id")
        # As outlook_mail: to the Reply-To, else the sender; reply_all adds the
        # original To (and its Cc as Cc); the account's own address left out.
        # A message of the user's own (sent by them) goes to its recipients,
        # as Gmail's own Reply does.
        mine = (bool(sender) and sender[0].lower() == own) or (
            "SENT" in (message.get("labelIds") or []))
        # The original To only where the reply uses it (a plain reply to a
        # mail sent to an undisclosed group still works).
        original_to = (_addresses(head.get("to", ""), "message_id")
                       if mine or reply_all else [])
        first = original_to if mine else (reply_to or sender)
        to = _dedupe([*first, *original_to] if reply_all else first, minus={own})
        if not to:
            raise mc.ArgumentError("message_id", NOBODY_RULE)
        cc: list[str] = []
        if reply_all:
            cc = _dedupe(_addresses(head.get("cc", ""), "message_id"),
                         minus={own, *(a.lower() for a in to)})
        mc.check_recipient_count(to, cc)
        thread_id = message.get("threadId")
        in_reply_to, references = _references(head)
        return {"message_id": message_id, "reply_all": reply_all, "to": to, "cc": cc,
                "subject": _clean_subject(head.get("subject", "")),
                "thread_id": thread_id if isinstance(thread_id, str)
                and ID_RE.fullmatch(thread_id) else "",
                "in_reply_to": in_reply_to, "references": references}

    async def draft_state(self, draft_id: str, *, timeout: float | None = None,
                          retries: int = READ_RETRIES) -> dict[str, str]:
        """What identifies the version of a draft that ``drafts.send`` would
        send: its message id (Gmail renews it at every change) and the
        SHA-256 of its raw RFC 822 form (every part, HTML and hidden content
        included)."""
        draft = await self.http.call("GET", f"{ME}/drafts/{_segment(draft_id)}",
                                     params={"format": "raw"}, retries=retries,
                                     timeout=timeout)
        message = draft.get("message")
        if not isinstance(message, dict):
            raise GmailError("provider_error")
        message_id = message.get("id")
        digest = await asyncio.to_thread(raw_digest, message.get("raw"))
        if not isinstance(message_id, str) or not ID_RE.fullmatch(message_id) or not digest:
            raise GmailError("provider_error")
        return {"draft_message_id": message_id, "raw_digest": digest}

    async def draft_view(self, draft_id: str) -> dict[str, Any]:
        """A draft as the card shows it, plus :meth:`draft_state` of the same
        version (``ArgumentError`` when it cannot be sent from here)."""
        draft = await self.http.call("GET", f"{ME}/drafts/{_segment(draft_id)}",
                                     params={"format": "full"}, retries=READ_RETRIES)
        message = draft.get("message")
        if not isinstance(message, dict):
            raise GmailError("provider_error")
        payload = message.get("payload") or {}
        _single_headers(payload, ("to", "cc", "bcc"), "draft_id", DRAFT_ADDRESS_RULE)
        head = _headers(payload)
        to = _addresses(head.get("to", ""), "draft_id", DRAFT_ADDRESS_RULE)
        cc = _addresses(head.get("cc", ""), "draft_id", DRAFT_ADDRESS_RULE)
        bcc = _addresses(head.get("bcc", ""), "draft_id", DRAFT_ADDRESS_RULE)
        if not to and not cc and not bcc:
            raise mc.ArgumentError("draft_id", "the draft has no recipient")
        mc.check_recipient_count(to, cc, bcc)
        if _attachments(payload):
            raise mc.ArgumentError("draft_id", ATTACHMENT_RULE)
        subject = head.get("subject", "")
        if mc.has_control(subject) or len(subject) > mc.SUBJECT_MAX:
            raise mc.ArgumentError("draft_id", "the draft's subject cannot be shown on a card")
        body = await asyncio.to_thread(body_text, payload)
        if len(body) > mc.BODY_MAX or mc.has_control(body, lines=True):
            raise mc.ArgumentError("draft_id", "the draft's body cannot be shown on a card")
        state = await self.draft_state(draft_id)
        if state["draft_message_id"] != message.get("id"):
            raise mc.ArgumentError("draft_id", DRAFT_MOVED_RULE)
        view: dict[str, Any] = {"to": to, "cc": cc, "bcc": bcc, "subject": subject,
                                "body": body, "body_digest": mc.body_digest(body), **state}
        if has_html(payload):
            view[mc.FORMATTED_KEY] = True
        return view


def _refusal(exc: BaseException, *, wrote: bool = False) -> dict[str, Any]:
    """The tool answer of a failed call (a fixed text, never Gmail's)."""
    if isinstance(exc, mc.ArgumentError):
        return exc.as_error()
    if isinstance(exc, GmailError):
        if wrote and exc.left:
            return mc.error("outcome_unknown")
        return mc.error(exc.code)
    return mc.error("provider_error")


def _sized(answer: dict[str, Any]) -> dict[str, Any]:
    return mc.error("result_too_large") if result_chars(answer) > RESULT_MAX else answer


# ---------------------------------------------------------------------------
# The toolset of one turn
# ---------------------------------------------------------------------------
SEARCH_DOC = (
    "Search the user's own mailbox. folder: inbox, sent, drafts or archive; query: Gmail "
    "search words (at most 200 characters); unread_only; days: 1 to 365; limit: 1 to 25. "
    "Answers messages with id, subject, from, received, preview, is_read and "
    "has_attachments, and more when there are further matches. ")
READ_DOC = (
    "Read one message by its id (from mail_search) in parts of 20,000 characters: pass "
    "next_start as start to read on. Answers subject, from, to, cc, received, body, "
    "body_chars, next_start and the names and sizes of attachments. ")
DRAFT_DOC = (
    "Save a new draft in the user's mailbox (nothing is sent). to and cc: addresses "
    "local@domain, at most 20 in all; subject: one line, at most 255 characters; body: plain "
    "text, at most 20,000 characters. Answers draft_id.")
REPLY_DRAFT_DOC = (
    "Save a draft reply to a message (nothing is sent). The recipients are taken from the "
    "message (reply_all adds its other recipients). Answers draft_id.")
SEND_DOC = (
    "Send a new mail from the user's account. to and cc: addresses local@domain, at most "
    "20 in all; subject: one line; body: plain text, at most 20,000 characters. ")
SEND_REPLY_DOC = (
    "Send a reply to a message (by its id). The recipients are taken from the message "
    "(reply_all adds its other recipients), never named by you. ")
SEND_DRAFT_DOC = "Send one of the user's drafts as it is, by its draft_id. "


def build_toolset(ctx: Any) -> Awaitable[FunctionToolset]:
    return _build(ctx)


async def _build(ctx: Any) -> FunctionToolset:
    key = ctx.sign_in_key
    spec = await find_oauth_spec(key) if key else None
    if spec is None:
        raise RuntimeError("no sign-in configuration for this connector")
    client = gh.make_client(key, spec)
    ctx.on_close(client.aclose)
    box = GmailMailbox(GmailHttp(client))
    config = ctx.config

    async def _propose(action: str, args: dict[str, Any]) -> dict[str, Any]:
        code = mc.recheck(action, args, config)
        if code == "recipient_not_allowed":
            return mc.error(code)
        if code is not None:
            return mc.error("invalid_argument", argument="to", rule="no recipient")
        return await cf.propose(ctx.propose, connector_id=ctx.connector_id, action=action,
                                args=args)

    async def mail_search(query: str = "", folder: str = "inbox", unread_only: bool = False,
                          days: int = 30, limit: int = 10) -> dict[str, Any]:
        try:
            answer = await box.search(
                query=mc.check_query(query), folder=mc.check_folder(folder),
                unread_only=mc.check_bool(unread_only, "unread_only"),
                days=mc.check_int(days, "days", 1, mc.DAYS_MAX),
                limit=mc.check_int(limit, "limit", 1, mc.LIMIT_MAX))
        except (mc.ArgumentError, GmailError) as exc:
            return _refusal(exc)
        return _sized(answer)

    async def mail_read(message_id: str, start: int = 0) -> dict[str, Any]:
        try:
            answer = await box.read(_check_id(message_id, "message_id"),
                                    mc.check_int(start, "start", 0, START_MAX))
        except (mc.ArgumentError, GmailError) as exc:
            return _refusal(exc)
        return _sized(answer)

    async def mail_create_draft(to: list[str], subject: str, body: str,
                                cc: list[str] | None = None) -> dict[str, Any]:
        try:
            to_ = mc.check_addresses(to, "to", required=True)
            cc_ = mc.check_addresses(cc, "cc", required=False)
            mc.check_recipient_count(to_, cc_)
            raw = build_raw(to=to_, cc=cc_, subject=mc.check_subject(subject),
                            body=mc.check_body(body))
            created = await box.http.call("POST", f"{ME}/drafts",
                                          payload={"message": {"raw": raw}})
        except (mc.ArgumentError, GmailError) as exc:
            return _refusal(exc, wrote=True)
        return _draft_answer(created)

    async def mail_create_reply_draft(message_id: str, body: str,
                                      reply_all: bool = False) -> dict[str, Any]:
        try:
            text = mc.check_body(body)
            plan = await box.reply_plan(_check_id(message_id, "message_id"),
                                        mc.check_bool(reply_all, "reply_all"))
            raw = build_raw(to=plan["to"], cc=plan["cc"], subject=reply_subject(plan["subject"]),
                            body=text, in_reply_to=plan["in_reply_to"],
                            references=plan["references"])
        except (mc.ArgumentError, GmailError) as exc:
            # Only read so far: nothing was written.
            return _refusal(exc)
        message: dict[str, Any] = {"raw": raw}
        if plan["thread_id"]:
            message["threadId"] = plan["thread_id"]
        try:
            created = await box.http.call("POST", f"{ME}/drafts", payload={"message": message})
        except GmailError as exc:
            return _refusal(exc, wrote=True)
        return _draft_answer(created)

    async def mail_send(to: list[str], subject: str, body: str,
                        cc: list[str] | None = None) -> dict[str, Any]:
        try:
            to_ = mc.check_addresses(to, "to", required=True)
            cc_ = mc.check_addresses(cc, "cc", required=False)
            mc.check_recipient_count(to_, cc_)
            args = {"account": await account_label(key, ctx.owner), "to": to_, "cc": cc_,
                    "subject": mc.check_subject(subject), "body": mc.check_body(body)}
        except mc.ArgumentError as exc:
            return exc.as_error()
        return await _propose(mc.SEND, args)

    async def mail_send_reply(message_id: str, body: str,
                              reply_all: bool = False) -> dict[str, Any]:
        try:
            text = mc.check_body(body)
            plan = await box.reply_plan(_check_id(message_id, "message_id"),
                                        mc.check_bool(reply_all, "reply_all"))
        except (mc.ArgumentError, GmailError) as exc:
            return _refusal(exc)
        args = {"account": await account_label(key, ctx.owner), **plan, "body": text}
        return await _propose(mc.SEND_REPLY, args)

    async def mail_send_draft(draft_id: str) -> dict[str, Any]:
        try:
            view = await box.draft_view(_check_id(draft_id, "draft_id"))
        except (mc.ArgumentError, GmailError) as exc:
            return _refusal(exc)
        args = {"account": await account_label(key, ctx.owner), "draft_id": draft_id, **view}
        return await _propose(mc.SEND_DRAFT, args)

    toolset = FunctionToolset()
    for func, doc in ((mail_search, SEARCH_DOC + mc.DATA_NOTE),
                      (mail_read, READ_DOC + mc.DATA_NOTE),
                      (mail_create_draft, DRAFT_DOC),
                      (mail_create_reply_draft, REPLY_DRAFT_DOC)):
        toolset.add_function(func, description=doc)
    if config.get("allow_send") is True:
        for func, doc in ((mail_send, SEND_DOC), (mail_send_reply, SEND_REPLY_DOC),
                          (mail_send_draft, SEND_DRAFT_DOC)):
            toolset.add_function(func, description=doc + mc.SEND_NOTE)
    return toolset


def _draft_answer(created: dict[str, Any]) -> dict[str, Any]:
    draft_id = created.get("id")
    if not isinstance(draft_id, str) or not ID_RE.fullmatch(draft_id):
        return mc.error("outcome_unknown")
    return {"draft_id": draft_id}


# ---------------------------------------------------------------------------
# The executor (after the user's click)
# ---------------------------------------------------------------------------
def _outcome(code: str) -> dict[str, Any]:
    return {"outcome": code}


def _draft_changed(args: dict[str, Any], state: dict[str, str]) -> bool:
    """The draft read now is not the version the card showed: its message id
    or its raw digest differ (the raw form covers recipients, subject, every
    body part and attachments, so the card's fields need no compare of their
    own)."""
    return not (
        state["draft_message_id"] == args.get("draft_message_id")
        and state["raw_digest"] == args.get("raw_digest"))


async def execute(action: str, args: dict[str, Any], ctx: Any, *,
                  sign_in_key: str) -> dict[str, Any]:
    """Send the stored ``args`` of ``action`` once (see the module); an
    outcome of ``confirmations``. Runs as the deciding user: the token key is
    ``ctx.owner`` (``signin.token_owner()`` of the deciding request) and the
    sign-in key ``ctx.sign_in_key`` (``sign_in_key`` when the context has
    none)."""
    if getattr(ctx, "owner", None) is None or signin.token_owner() != ctx.owner:
        return _outcome("sign_in_required")
    # The mechanism checks the entry's actions; checked here once more, so a
    # send never rests on one check.
    if ctx.config.get("allow_send") is not True or action not in mc.SEND_TOOLS:
        return _outcome("not_allowed")
    sign_in_key = getattr(ctx, "sign_in_key", None) or sign_in_key
    code = mc.recheck(action, args, ctx.config)
    if code is not None:
        return _outcome(code)
    try:
        spec = await find_oauth_spec(sign_in_key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("gmail connector: sign-in configuration unreadable (%s)",
                       type(exc).__name__)
        return _outcome("connector_unavailable")
    if spec is None:
        return _outcome("connector_unavailable")
    try:
        path, payload = _send_request(action, args)
    except (ValueError, mc.ArgumentError):
        return _outcome("not_allowed")
    async with gh.make_client(sign_in_key, spec) as client:
        http = GmailHttp(client)
        if action == mc.SEND_DRAFT:
            try:
                state = await GmailMailbox(http).draft_state(
                    args["draft_id"], timeout=RECHECK_TIMEOUT_SECONDS, retries=0)
            except OAuthAuthorizationRequired:
                return _outcome("sign_in_required")
            except GmailError as exc:
                return _outcome(_OUTCOME_OF.get(exc.code, "provider_error"))
            if _draft_changed(args, state):
                return _outcome("draft_changed")
        try:
            sent = await http.call("POST", path, payload=payload)
        except OAuthAuthorizationRequired:
            # Raised before the request left, or after Gmail answered 401.
            return _outcome("sign_in_required")
        except GmailError as exc:
            if exc.left:
                logger.warning("gmail connector: outcome of a send unknown (%s)", exc.code)
                return _outcome(cf.UNKNOWN_OUTCOME)
            return _outcome(_OUTCOME_OF.get(exc.code, "provider_error"))
    if not isinstance(sent.get("id"), str) or not ID_RE.fullmatch(sent["id"]):
        return _outcome(cf.UNKNOWN_OUTCOME)
    return _outcome("sent")


def _send_request(action: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The one request that sends ``args`` (built before anything is read)."""
    if action == mc.SEND_DRAFT:
        return f"{ME}/drafts/send", {"id": _check_id(args.get("draft_id"), "draft_id")}
    to = mc.check_addresses(args.get("to"), "to", required=True)
    cc = mc.check_addresses(args.get("cc"), "cc", required=False)
    body = mc.check_body(args.get("body"))
    if action == mc.SEND:
        raw = build_raw(to=to, cc=cc, subject=mc.check_subject(args.get("subject")), body=body)
        return f"{ME}/messages/send", {"raw": raw}
    if action == mc.SEND_REPLY:
        subject = reply_subject(mc.check_subject(args.get("subject"), required=False))
        raw = build_raw(to=to, cc=cc, subject=subject, body=body,
                        in_reply_to=str(args.get("in_reply_to") or ""),
                        references=str(args.get("references") or ""))
        payload: dict[str, Any] = {"raw": raw}
        thread_id = args.get("thread_id")
        if thread_id:
            payload["threadId"] = _check_id(thread_id, "thread_id")
        return f"{ME}/messages/send", payload
    raise ValueError("action")


__all__ = [
    "GmailMailbox", "ID_RE", "body_text", "build_raw", "build_toolset", "execute",
    "html_text", "reply_subject",
]
