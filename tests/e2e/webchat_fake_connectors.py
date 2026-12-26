"""Connectors for the web chat fake server (``webchat_fake_server.py``).

TEST-ONLY, standard library only. Answers as the API contract of
``docs/plans/2026-12-23-connector-library.md`` ("Web chat") says, with
in-memory state and demo data only:

- ``GET /my/connectors`` -> ``{limits: {enabled: 10}, connectors: [Item]}``
  ordered by slug (an advanced entry only for a developer); ``PUT /my/connectors/{id}``
  ``{enabled: <strict bool>}`` -> Item (404 ``No such connector``, 409 ``You
  can enable at most 10 connectors``); ``DELETE /my/connectors/{id}/sign-in``
  -> ``{disconnected: [id]}`` (every visible connector of the sign-in, the one
  asked for included; ``[]`` for an entry without a sign-in; their pending
  cards become ``expired`` / ``disconnected``).
- ``GET /my/connectors/{id}/sign-in`` is a window, not an AJAX call: a page
  of the "example provider" that signs in after 3 seconds (the token is set
  by a timer, so the page's 2 s re-read sees "waiting" first) and closes
  itself. Refusals are the fixed texts of the contract on a 400 page.
- ``GET|POST /conversations/{cid}/confirmations/{id}``: the Card; the
  decision's refusals in the contract's order (404, 413, 422, 409) with its
  fixed texts. A confirmed card is "sent" after 0.6 s and answered ``done``.
- A turn whose text holds "mail", "meeting" or "expired" is answered by
  ``turn``: a meeting is a ``confirm`` card at once; otherwise a ``connector``
  part when the mail connector needs a sign-in, else a ``confirm`` card (a
  mail with a long body, or a card that already expired). A stored ``confirm`` part is ``{type, id}`` and is
  answered as ``{type, id, card: Card | null}`` by ``resolve_parts``. A confirm
  of a connector the user switched off meanwhile is 409 ``This request can no
  longer be sent.`` and the card ``failed``.
- Microsoft Teams and SharePoint (2.67.0): a turn whose text holds "teams"
  is a Teams card (``teams_post_message``; with "reply" ``teams_reply_message``,
  with "chat" ``teams_send_chat_message``), one holding "upload" a SharePoint
  ``files_upload`` card (no body). A confirmed post or reply is ``posted``, a
  chat message ``sent``, an upload ``uploaded``; a second upload of the same
  file name into the same folder fails ``name_taken``. Both entries share one
  sign-in and need it first, so their rows show the notice.
- personal agents: ``connectors`` (``null`` or at most 10 ids of entries the
  user may enable, else 422 at ``connectors[i]``).
"""
# ruff: noqa: E501
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone

MAX_ENABLED = 10
BODY_MAX = 4096
NO_CONNECTOR = "No such connector"
LIMIT = "You can enable at most 10 connectors"
NO_CONFIRMATION = "No such confirmation"
TOO_LARGE = "The request body is larger than 4 KB"
BODY_SHAPE = "The body must hold decision and digest, and nothing else"
BAD_DECISION = "decision must be confirm or decline"
EXPIRED = "This request has expired."
DECIDED = "This request was already decided."
CHANGED = "This request changed: reload it."
NO_LONGER = "This request can no longer be sent."
ACCOUNT = "alice@example.test"

# key = the sign-in key; Work mail and Calendar share one app registration
ENTRIES = [
    {"id": "c-mail", "slug": "work_mail", "type": "outlook_mail", "name": "Work mail", "description": "Your Outlook mailbox at Example", "audience": "everyone", "kind": "personal", "key": "ms"},
    {"id": "c-cal", "slug": "calendar", "type": "outlook_calendar", "name": "Calendar", "description": "Your Outlook calendar", "audience": "everyone", "kind": "personal", "key": "ms"},
    {"id": "c-gmail", "slug": "old_mail", "type": "gmail", "name": "Old mailbox", "description": "A Gmail mailbox of acme-example", "audience": "everyone", "kind": "personal", "key": "google"},
    {"id": "c-tickets", "slug": "tickets", "type": "mcp", "name": "Tickets", "description": "The ticket system of acme-example (one technical user)", "audience": "everyone", "kind": "shared", "key": None},
    {"id": "c-docs", "slug": "docs", "type": "agent_tools", "name": "Example docs", "description": "The tools of the docs agent", "audience": "everyone", "kind": "agent_tools", "key": None},
    {"id": "c-teams", "slug": "team_chat", "type": "teams", "name": "Team chat", "description": "Your Microsoft Teams at Example", "audience": "everyone", "kind": "personal", "key": "ms-collab"},
    {"id": "c-files", "slug": "team_files", "type": "sharepoint", "name": "Team files", "description": "SharePoint sites and OneDrive at Example", "audience": "everyone", "kind": "personal", "key": "ms-collab"},
    {"id": "c-dev", "slug": "dev_system", "type": "mcp", "name": "Dev system", "description": "An example development system", "audience": "advanced", "kind": "personal", "key": "https://mcp.example.com/dev"},
    # enabled once, no longer offered (the admin switched it off): listed only while enabled, status unavailable
    {"id": "c-retired", "slug": "retired_tools", "type": "mcp", "name": "Retired tools", "description": "A tool server of acme-example that was switched off", "audience": "everyone", "kind": "personal", "key": "https://mcp.example.com/retired", "offered": False},
]
# the server's closed list of card actions (CARD_ACTIONS); "unknown" is a stored action its type does not declare
CARD_ACTIONS = {"mail_send", "mail_send_reply", "mail_send_draft", "calendar_create_event", "calendar_update_event",
                "calendar_cancel_event", "run_tool", "teams_post_message", "teams_reply_message",
                "teams_send_chat_message", "files_upload"}
# a declined card's outcome text per action (mail and anything else: "Not sent")
DECLINED_TEXTS = {
    "calendar_create_event": "Not created: you chose not to create the meeting.",
    "calendar_update_event": "Not changed: you chose not to change the meeting.",
    "calendar_cancel_event": "Not cancelled: you kept the meeting.",
    "run_tool": "Not run: you chose not to run it.",
    "teams_post_message": "Not posted: you chose not to post it.",
    "teams_reply_message": "Not posted: you chose not to post it.",
    "files_upload": "Not uploaded: you chose not to upload it.",
}
# a confirmed card's outcome per action (anything else: "sent")
DONE_OUTCOMES = {
    "calendar_create_event": ("created", "Meeting created."),
    "run_tool": ("done", "Done."),
    "teams_post_message": ("posted", "Posted."),
    "teams_reply_message": ("posted", "Posted."),
    "files_upload": ("uploaded", "Uploaded."),
}
NAME_TAKEN = "Not uploaded: a file of this name is already in the folder."
# the types whose card names the user's own account
OWN_ACCOUNT_TYPES = ("outlook_mail", "outlook_calendar", "gmail", "teams", "sharepoint")
KIND_STATUS = {"shared": "shared", "agent_tools": "agent_tools", "single_sign_on": "single_sign_on"}

LONG_BODY = (
    "Hello Bob,\n\nhere are the numbers of the quarter you asked for. "
    "Revenue rose by 4 % against the plan; the costs stayed where they were.\n\n"
    + "\n".join(f"- Line {i}: the figure of month {i % 12 + 1} is {1000 + i * 37} EUR, as in the attached report of acme-example." for i in range(1, 41))
    + "\n\n<b>This is not bold</b> and **this is not markdown**: the card shows what is sent.\n\nKind regards,\nAlice"
)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def now() -> datetime:
    return datetime.now(timezone.utc)


class ConnectorFake:
    def __init__(self, *, developer: bool, on: bool = True) -> None:
        self.on = on
        self.developer = developer
        self.lock = threading.Lock()
        self.enabled = {"c-mail", "c-cal", "c-gmail", "c-tickets", "c-retired", "c-teams", "c-files"}
        self.tokens: dict[str, dict] = {"google": {"account": "alice.old@example.test", "expired": True}}
        self.cards: dict[str, dict] = {}
        self.uploaded: set[tuple[str, str]] = set()  # (folder, file name) already uploaded

    # ---- the list ----
    def entries(self) -> list[dict]:
        """The entries the caller may see, ordered by slug (as the backend answers)."""
        return sorted((e for e in ENTRIES if (e["audience"] == "everyone" or self.developer) and self.offered(e) or e["id"] in self.enabled and not self.offered(e)),
                      key=lambda e: e["slug"])

    @staticmethod
    def offered(e: dict) -> bool:
        return e.get("offered", True)

    def entry(self, cid: str) -> dict | None:
        return next((e for e in self.entries() if e["id"] == cid), None)

    def status(self, e: dict) -> tuple[str, str | None]:
        if not self.offered(e):
            return "unavailable", None
        if e["id"] not in self.enabled:
            return "not_enabled", None
        if e["kind"] in KIND_STATUS:
            return KIND_STATUS[e["kind"]], None
        tok = self.tokens.get(e["key"])
        if tok is None:
            return "needs_sign_in", None
        if tok.get("expired"):
            return "sign_in_expired", None
        return "connected", tok["account"]

    def item(self, e: dict) -> dict:
        status, account = self.status(e)
        shares = [] if not self.offered(e) else [o["id"] for o in self.entries() if o["id"] != e["id"] and e["key"] and o["key"] == e["key"] and self.offered(o)]
        return {"id": e["id"], "slug": e["slug"], "type": e["type"], "connector_type": e["type"], "name": e["name"], "description": e["description"],
                "audience": e["audience"], "kind": e["kind"], "enabled": e["id"] in self.enabled, "status": status,
                "account": account, "shares_sign_in": shares}

    def context_tools(self) -> list[dict]:
        with self.lock:
            return [{"kind": "connector", "name": e["slug"], "connector": e["name"], "status": self.status(e)[0]}
                    for e in self.entries() if e["id"] in self.enabled]

    # ---- /my/connectors ----
    def handle_my(self, h, method: str, parts: list[str]) -> None:
        if not self.on:
            return h.detail(404, "Not Found")
        if not parts:
            if method != "GET":
                return h.detail(405, "method not allowed")
            with self.lock:
                return h.send_json(200, {"limits": {"enabled": MAX_ENABLED}, "connectors": [self.item(e) for e in self.entries()]})
        with self.lock:
            e = self.entry(parts[0])
        if e is None:
            return h.detail(404, NO_CONNECTOR)
        if len(parts) == 1 and method == "PUT":
            try:
                body = json.loads(h.body() or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict) or set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                return h.send_json(422, {"detail": [{"loc": ["body", "enabled"], "msg": "must be a boolean", "type": "value_error"}]})
            with self.lock:
                if body["enabled"] and not self.offered(e):
                    return h.detail(404, NO_CONNECTOR)
                # the limit counts every enablement row, unavailable ones included
                if body["enabled"] and e["id"] not in self.enabled and len(self.enabled) >= MAX_ENABLED:
                    return h.detail(409, LIMIT)
                (self.enabled.add if body["enabled"] else self.enabled.discard)(e["id"])
                return h.send_json(200, self.item(e))
        if len(parts) == 2 and parts[1] == "sign-in" and method == "DELETE":
            with self.lock:
                # every visible entry of the sign-in key, this one included; none for an entry without a sign-in
                ids = [] if not self.offered(e) else [o["id"] for o in self.entries() if e["key"] and o["key"] == e["key"] and self.offered(o)]
                if e["key"] and self.offered(e):
                    self.tokens.pop(e["key"], None)
                for c in self.cards.values():
                    if c["connector"]["id"] in ids and c["status"] == "pending":
                        c.update(status="expired", outcome={"code": "disconnected", "message": "Not sent: the connector was disconnected."}, decided_at=iso(now()))
            return h.send_json(200, {"disconnected": ids})
        return h.detail(404, "not found")

    def sign_in_page(self, h, cid: str) -> None:
        """GET /my/connectors/{id}/sign-in (a window): the example provider signs in after 3 seconds."""
        with self.lock:
            e = self.entry(cid) if self.on else None
            refusal = ("This connector is not available." if e is None or not self.offered(e) else "Enable the connector first." if e["id"] not in self.enabled
                       else "This connector needs no sign-in." if e["kind"] != "personal" else None)
        if refusal:
            page = f"<!doctype html><meta charset=utf-8><title>Cannot sign in</title><h1>Cannot sign in</h1><p>{refusal}</p>".encode()
            return h.send_bytes(400, page, "text/html; charset=utf-8")
        key = e["key"]

        def done() -> None:
            with self.lock:
                self.tokens[key] = {"account": ACCOUNT, "expired": False}
        threading.Timer(3.0, done).start()
        page = ("<!doctype html><meta charset=utf-8><title>Example provider</title>"
                "<body style='font:15px system-ui;padding:24px'><h1 style='font-size:18px'>Example provider (demo)</h1>"
                f"<p>Signing in as {ACCOUNT}&hellip;</p><p>This window closes by itself.</p>"
                "<script>setTimeout(function(){window.close()},4000)</script>").encode()
        return h.send_bytes(200, page, "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    # ---- confirmations ----
    def card(self, c: dict) -> dict:
        out = {k: v for k, v in c.items() if k != "conversation_id"}
        if out["status"] == "pending" and datetime.fromisoformat(out["expires_at"].replace("Z", "+00:00")) <= now():
            c.update(status="expired", decided_at=iso(now()), outcome={"code": "expired", "message": "Expired: nothing was sent."})
            out = {k: v for k, v in c.items() if k != "conversation_id"}
        return out

    def handle_confirm(self, h, method: str, conv_id: str, parts: list[str]) -> None:
        if not self.on or len(parts) != 1:
            return h.detail(404, "Not Found")
        cid = parts[0]
        with self.lock:
            c = self.cards.get(cid)
            if c is None or c["conversation_id"] != conv_id:
                return h.detail(404, NO_CONFIRMATION)
            if method == "GET":
                return h.send_json(200, self.card(c))
        if method != "POST":
            return h.detail(405, "method not allowed")
        raw = h.body()
        if len(raw) > BODY_MAX:
            return h.detail(413, TOO_LARGE)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"decision", "digest"} or not isinstance(body["digest"], str):
            return h.detail(422, BODY_SHAPE)
        if body["decision"] not in ("confirm", "decline"):
            return h.detail(422, BAD_DECISION)
        with self.lock:
            cur = self.card(c)
            if cur["status"] == "expired":
                return h.detail(409, EXPIRED)
            if cur["status"] != "pending":
                return h.detail(409, DECIDED)
            if body["digest"] != c["digest"]:
                return h.detail(409, CHANGED)
            if body["decision"] == "decline":
                message = DECLINED_TEXTS.get(c["action"], "Not sent: you chose not to send it.")
                c.update(status="declined", decided_at=iso(now()), outcome={"code": "declined", "message": message})
                return h.send_json(200, self.card(c))
            if c["connector"]["id"] not in self.enabled:
                # the user switched the connector off meanwhile: the row fails, the decision is refused
                c.update(status="failed", decided_at=iso(now()), outcome={"code": "connector_unavailable", "message": "Not sent: the connector is no longer available."})
                return h.detail(409, NO_LONGER)
            if c["action"] not in CARD_ACTIONS:
                # an action its type does not declare: refused, nothing sent
                c.update(status="failed", decided_at=iso(now()), outcome={"code": "not_allowed", "message": "Not sent: the connector no longer allows this."})
                return h.detail(409, NO_LONGER)
            c.update(status="sending")
        threading.Event().wait(0.6)  # the one send
        with self.lock:
            if c["action"] == "files_upload":
                values = {f["label"]: f["value"] for f in c["fields"]}
                target = (values.get("Folder"), values.get("File name"))
                if target in self.uploaded:
                    c.update(status="failed", decided_at=iso(now()), outcome={"code": "name_taken", "message": NAME_TAKEN})
                    return h.send_json(200, self.card(c))
                self.uploaded.add(target)
            code, message = DONE_OUTCOMES.get(c["action"], ("sent", "Sent."))
            c.update(status="done", decided_at=iso(now()), outcome={"code": code, "message": message})
            return h.send_json(200, self.card(c))

    def resolve_parts(self, detail: dict) -> dict:
        """A stored `confirm` part {type, id} is answered as {type, id, card: Card | null}."""
        with self.lock:
            for m in detail.get("messages", []):
                m["parts"] = [{"type": "confirm", "id": p.get("id"), "card": self.card(self.cards[p["id"]]) if p.get("id") in self.cards else None}
                              if p.get("type") == "confirm" else p for p in m.get("parts", [])]
        return detail

    def propose(self, conv_id: str, action: str, title: str, entry_id: str, fields: list[dict], body: str, *, expired: bool = False) -> dict:
        if action not in CARD_ACTIONS and action != "unknown":
            raise ValueError("not an action of the closed list")
        e = next(x for x in ENTRIES if x["id"] == entry_id)
        # the user's mailbox for personal mail and calendar; null otherwise: a shared or agent_tools
        # entry has no account that could honestly be shown (the card says "Shared access")
        account = ACCOUNT if e["type"] in OWN_ACCOUNT_TYPES and e["kind"] == "personal" else None
        t = now()
        cid = str(uuid.uuid4())
        canon = json.dumps([action, entry_id, fields, body], sort_keys=True)
        c = {"id": cid, "conversation_id": conv_id, "connector": {"id": e["id"], "name": e["name"], "type": e["type"], "kind": e["kind"]},
             "connector_type": e["type"], "action": action,
             "title": title, "account": account, "fields": fields, "body": body, "status": "pending", "outcome": None,
             "created_at": iso(t - timedelta(minutes=31) if expired else t), "expires_at": iso(t - timedelta(minutes=1) if expired else t + timedelta(minutes=30)),
             "decided_at": None, "digest": hashlib.sha256(canon.encode()).hexdigest()}
        with self.lock:
            self.cards[cid] = c
            return self.card(c)

    # ---- the scripted turn ----
    @staticmethod
    def wants(text: str) -> bool:
        t = text.lower()
        return any(w in t for w in ("mail", "meeting", "expired", "ticket", "legacy", "teams", "upload"))

    def turn(self, text: str, conv_id: str) -> list[tuple[str, object]]:
        """-> [(event, data)]: text deltas, a connector part or a confirm card."""
        t = text.lower()
        if "ticket" in t:
            card = self.propose(conv_id, "run_tool", "Run create_ticket", "c-tickets",
                                [{"label": "Title", "value": "Printer on floor 2"}, {"label": "Priority", "value": 3}], "")
            return [("text", "I prepared the ticket. Check it on the card: nothing runs until you confirm."), ("confirm", card)]
        if "upload" in t:
            card = self.propose(conv_id, "files_upload", "Upload file", "c-files",
                                [{"label": "Site", "value": "https://contoso.sharepoint.com/sites/example"},
                                 {"label": "Folder", "value": "Shared Documents/Reports"}, {"label": "File name", "value": "report.xlsx"},
                                 {"label": "Size", "value": "1.2 MB"},
                                 {"label": "Type", "value": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}], "")
            return [("text", "I prepared the upload. Check it on the card: nothing is uploaded until you confirm."), ("confirm", card)]
        if "teams" in t:
            if "chat" in t:
                card = self.propose(conv_id, "teams_send_chat_message", "Send chat message", "c-teams",
                                    [{"label": "Chat", "value": "Chat with Bob Example, Carol Example"},
                                     {"label": "Members", "value": "3 people: Alice Example, Bob Example, Carol Example"}],
                                    "See you at nine.")
            elif "reply" in t:
                card = self.propose(conv_id, "teams_reply_message", "Reply in channel", "c-teams",
                                    [{"label": "Team", "value": "Example team"}, {"label": "Channel", "value": "General"},
                                     {"label": "In reply to", "value": "Bob Example, Thu 24 Dec 2026, 09:00 UTC: Who has the numbers of the quarter?"}],
                                    "I do: they are in the report on the team site.")
            else:
                card = self.propose(conv_id, "teams_post_message", "Post in channel", "c-teams",
                                    [{"label": "Team", "value": "Example team"}, {"label": "Channel", "value": "General"}],
                                    "The numbers of the quarter are in.\n\n<b>This is not bold</b> and **this is not markdown**: the card shows what is posted.")
            return [("text", "I wrote the message. Check it on the card: nothing is posted until you confirm."), ("confirm", card)]
        if "legacy" in t:
            card = self.propose(conv_id, "unknown", "Request", "c-mail", [{"label": "Subject", "value": "An older request"}], "")
            return [("text", "This request cannot be sent any more."), ("confirm", card)]
        if "meeting" in t:
            card = self.propose(conv_id, "calendar_create_event", "Create meeting", "c-cal",
                                [{"label": "Subject", "value": "Quarter review"}, {"label": "When", "value": "Tue 29 Dec 2026, 09:00 UTC to 09:30 UTC"},
                                 {"label": "Attendees", "value": ["bob@example.test", "carol@example.test"]}, {"label": "Online meeting", "value": True}],
                                "Agenda: the numbers of the quarter.")
            return [("text", "I prepared the meeting. Check it on the card: nothing is sent until you confirm."), ("confirm", card)]
        with self.lock:
            mail = next(e for e in ENTRIES if e["id"] == "c-mail")
            status, _ = self.status(mail)
        if status != "connected":
            return [("text", "I can prepare that mail once your Work mail is connected."),
                    ("connector", {"connector_id": mail["id"], "name": mail["name"], "status": status if status != "not_enabled" else "needs_sign_in",
                                   "connector_type": mail["type"]}),
                    ("note", "Work mail could not be attached: it needs a sign-in.")]
        card = self.propose(conv_id, "mail_send", "Send mail", "c-mail",
                            [{"label": "To", "value": ["bob@example.test"]}, {"label": "Cc", "value": ["carol@example.test"]},
                             {"label": "Subject", "value": "The numbers of the quarter"}],
                            LONG_BODY, expired="expired" in t)
        return [("text", "I wrote the mail. Check it on the card: nothing is sent until you confirm."), ("confirm", card)]

    # ---- personal agents ----
    def check_agent(self, body: dict, errors: list) -> None:
        """`connectors`: absent or null (all), or at most 10 distinct ids of entries the user may enable."""
        if "connectors" not in body or body["connectors"] is None:
            body["connectors"] = None
            return
        value = body["connectors"]
        if not isinstance(value, list) or len(value) > MAX_ENABLED or len(set(map(str, value))) != len(value):
            errors.append(("connectors", "too_many"))
            return
        known = {e["id"] for e in self.entries()}
        for i, v in enumerate(value):
            if v not in known:
                errors.append(("connectors", "not_a_connector", i))
