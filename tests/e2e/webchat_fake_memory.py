"""Agent memory for the web chat fake server (``webchat_fake_server.py``).

TEST-ONLY, standard library only. Answers as ``agents/webchat/memory_routes.py``
and ``memory_store.py`` do, in every case the page can reach, with in-memory
state. Each route checks in the real route's order:

- ``GET /my/memory`` -> ``{enabled, limits, scopes}``: ``shared`` ("About
  me") first and always listed, then the scopes that hold notes, sorted by
  kind (orchestrator, admin, mine) and then by name case-folded (a deleted
  personal agent's name is null and sorts as ""); notes newest first, each
  ``{id, title, summary, updated_at, updated_by}``. Every scope carries
  ``exists`` (its agent is usable now) and ``active`` (false: the notes are
  kept but this agent does not use memory for the user now).
- ``DELETE /my/memory`` deletes everything; with ``?scope=`` (even an empty
  one) the scope must have the right form, else 422 ``scope: not a memory
  scope``; a well-formed scope without notes is 204.
- ``PUT /my/memory/settings`` ``{enabled: bool}`` -> ``{enabled}``.
- ``GET /my/memory/notes/{id}``, ``DELETE`` (404 ``No such note``).
- ``POST /my/memory/notes``: body shape, then writable (422 ``scope: not a
  memory you can write to``), then title, then content, then the limit (409
  ``This memory is full (50 notes)``); 201.
- ``PUT /my/memory/notes/{id}``: body shape, then title, then content, then
  404: a bad title is refused before an unknown note is.

A body of the wrong shape is FastAPI's ``detail[]`` list (``loc``, ``msg``,
``type``; never the input); every rule refusal is a string ``detail`` with
the backend's fixed text. The title is made one line (``store.one_line``)
and counted in UTF-16 units, the content counted in code points.
``save_from_turn`` is what the scripted turn calls when the agent
"remembers" something. Every note is invented demo data.
"""
# ruff: noqa: E501
from __future__ import annotations

import json
import re
import threading
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import parse_qs, urlsplit

MAX_NOTES = 50
MAX_TITLE = 80
MAX_CONTENT = 4000
SUMMARY_MAX = 120
SCOPE_MAX = 80
BODY_TEXT_MAX = MAX_CONTENT * 2  # the route's bound of title and content
BODY_SCOPE_MAX = SCOPE_MAX * 2
NOTE_ID_MAX = 36
NO_NOTE = "No such note"
FULL = "This memory is full (50 notes)"
NO_SCOPE = "scope: not a memory scope"
NOT_WRITABLE = "scope: not a memory you can write to"
TITLE_RULE = "title: must be 1 to 80 characters on one line"
CONTENT_EMPTY = "content: must not be empty"
CONTENT_TOO_LONG = "content: must be at most 4,000 characters"
CONTENT_CONTROL = "content: control characters other than line feed and tab are not allowed"
ADMIN_NAME = re.compile(r"[a-zA-Z0-9_\- ]{1,64}")  # an admin agent's name, spaces allowed
MINE_ID = re.compile(r"[0-9a-f-]{1,36}")  # a personal agent's id
KIND_ORDER = {"shared": 0, "orchestrator": 1, "admin": 2, "mine": 3}

# (kind, name, exists, active) of an agent scope
Resolved = tuple[str, "str | None", bool, bool]


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def one_line(text: str, limit: int) -> str:
    """``agents.webchat.store.one_line``: no control, format or separator characters, whitespace collapsed, cut."""
    kept = "".join(" " if unicodedata.category(ch) in ("Cc", "Zl", "Zp") else ch
                   for ch in text if unicodedata.category(ch) not in ("Cf", "Cs", "Co", "Cn"))
    return " ".join(kept.split())[:limit].strip()


def summary_of(content: str) -> str:
    for line in content.splitlines():
        summary = one_line(line, SUMMARY_MAX)
        if summary:
            return summary
    return ""


def scope_kind(scope: object) -> str | None:
    """``memory_store.scope_kind``: the kind of a scope of the right form, else None."""
    if not isinstance(scope, str) or not 0 < len(scope) <= SCOPE_MAX:
        return None
    if scope in ("shared", "orchestrator"):
        return scope
    if scope.startswith("admin:"):
        name = scope[len("admin:"):]
        return "admin" if ADMIN_NAME.fullmatch(name) and name.strip() else None
    if scope.startswith("mine:") and MINE_ID.fullmatch(scope[len("mine:"):]):
        return "mine"
    return None


def clean_note(title: object, content: object) -> tuple[str, str] | str:
    """(title, content) as stored, or the refusal text, in the store's order: title, then content."""
    if not isinstance(title, str):
        return TITLE_RULE
    title = one_line(title, len(title))
    if not title or utf16_units(title) > MAX_TITLE:
        return TITLE_RULE
    if not isinstance(content, str):
        return CONTENT_EMPTY
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    if any(ch not in "\n\t" and unicodedata.category(ch) in ("Cc", "Cs") for ch in text):
        return CONTENT_CONTROL
    if not text.strip():
        return CONTENT_EMPTY
    if len(text) > MAX_CONTENT:
        return CONTENT_TOO_LONG
    return title, text


def shape_errors(body: object, fields: dict[str, tuple[type, int | None]]) -> list[dict]:
    """FastAPI's ``detail[]`` for a body that does not have the model's shape
    (``extra="forbid"``, strict types, the bounds of the route's model)."""
    if not isinstance(body, dict):
        return [{"loc": ["body"], "msg": "Input should be a valid dictionary or object to extract fields from",
                 "type": "model_attributes_type"}]
    errs = []
    for name, (typ, bound) in fields.items():
        if name not in body:
            errs.append({"loc": ["body", name], "msg": "Field required", "type": "missing"})
        elif typ is bool and not isinstance(body[name], bool):
            errs.append({"loc": ["body", name], "msg": "Input should be a valid boolean", "type": "bool_type"})
        elif typ is str and not isinstance(body[name], str):
            errs.append({"loc": ["body", name], "msg": "Input should be a valid string", "type": "string_type"})
        elif typ is str and bound is not None and len(body[name]) > bound:
            errs.append({"loc": ["body", name], "msg": f"String should have at most {bound} characters", "type": "string_too_long"})
    errs += [{"loc": ["body", k], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"}
             for k in body if k not in fields]
    return errs


NOTE_IN = {"scope": (str, BODY_SCOPE_MAX), "title": (str, BODY_TEXT_MAX), "content": (str, BODY_TEXT_MAX)}
NOTE_CHANGE = {"title": (str, BODY_TEXT_MAX), "content": (str, BODY_TEXT_MAX)}
SETTINGS_IN = {"enabled": (bool, None)}


class MemoryFake:
    """In-memory notes of the one signed-in user; `handle(h, method, parts, query)` serves one request.

    `resolve(scope) -> (kind, name, exists, active)` names an agent scope
    (the fake server's admin agents and personal agents).
    """

    def __init__(self, *, resolve: Callable[[str], Resolved]) -> None:
        self.resolve = resolve
        self.lock = threading.RLock()
        self.enabled = True
        self.notes: dict[str, dict] = {}
        self.seed()

    # ---- data ----
    def add(self, scope: str, title: str, content: str, by: str = "agent", at: datetime | None = None,
            conversation_id: str | None = None) -> dict:
        t = at or datetime.now(timezone.utc)
        n = {"id": str(uuid.uuid4()), "scope": scope, "title": title, "content": content, "updated_by": by,
             "conversation_id": conversation_id, "created_at": t, "updated_at": t}
        self.notes[n["id"]] = n
        return n

    def seed(self) -> None:
        t = datetime.now(timezone.utc)
        self.add("shared", "Answers in English, with tables", "Answer in English. Put lists of services or subaccounts in a table.", "user", t - timedelta(days=6))
        self.add("shared", "Works on the dev landscape", "Works mostly on the Example-dev directory (acme-core-dev, acme-sandbox).\nAsk before touching anything outside it.", "agent", t - timedelta(hours=5))
        self.add("shared", "Role", "Platform administrator of the BTP team.", "agent", t - timedelta(days=2))
        self.add("orchestrator", "Prefers short answers", "Start with the answer, then the details. No greetings.", "agent", t - timedelta(days=1))
        self.add("admin:btp-admin", "Entitlement report layout", "Sort entitlements by spare quota, largest first. Leave out services with zero quota.", "agent", t - timedelta(hours=26))
        self.add("admin:btp-admin", "Naming of subaccounts", "Subaccounts are named acme-<area>-<stage>.", "user", t - timedelta(days=9))
        # an agent whose memory an admin switched off: kept notes, not used
        self.add("admin:entitlement-analyst", "Unused quota threshold", "Flag quota nobody used in 60 days, not 90.", "agent", t - timedelta(days=3))
        self.add("admin:retired-helper", "Old ticket queue", "Tickets went to the PLAT queue.", "agent", t - timedelta(days=40))

    def count(self, scope: str) -> int:
        return sum(1 for n in self.notes.values() if n["scope"] == scope)

    def names(self, scope: str) -> Resolved:
        if scope == "shared":
            return "shared", "About me", True, True
        if scope_kind(scope) is None:
            return "admin", None, False, False
        return self.resolve(scope)

    def writable(self, scope: object) -> bool:
        """The page may add a note to shared, the orchestrator and an agent that exists and uses memory now."""
        if scope_kind(scope) is None:
            return False
        _, _, exists, active = self.names(scope)
        return exists and active

    @staticmethod
    def note_out(n: dict) -> dict:
        return {"id": n["id"], "scope": n["scope"], "title": n["title"], "content": n["content"],
                "updated_at": iso(n["updated_at"]), "updated_by": n["updated_by"]}

    def overview(self) -> dict:
        by_scope: dict[str, list[dict]] = {"shared": []}
        for n in sorted(self.notes.values(), key=lambda n: (-n["updated_at"].timestamp(), n["id"])):
            by_scope.setdefault(n["scope"], []).append(n)
        scopes = []
        for scope, notes in by_scope.items():
            kind, name, exists, active = self.names(scope)
            scopes.append({"scope": scope, "kind": scope_kind(scope) or kind, "name": name, "exists": exists,
                           "active": active,
                           "notes": [{"id": n["id"], "title": n["title"], "summary": summary_of(n["content"]),
                                      "updated_at": iso(n["updated_at"]), "updated_by": n["updated_by"]} for n in notes]})
        scopes.sort(key=lambda x: (KIND_ORDER.get(x["kind"], 9), (x["name"] or "").casefold(), x["scope"]))
        return {"enabled": self.enabled, "limits": {"notes": MAX_NOTES, "content": MAX_CONTENT, "title": MAX_TITLE},
                "scopes": scopes}

    def save_from_turn(self, scope: str, title: str, content: str, conversation_id: str | None) -> dict | None:
        """The agent saves a note during a scripted turn: the `memory` event's data, or None when off or full."""
        with self.lock:
            if not self.enabled or self.count(scope) >= MAX_NOTES:
                return None
            n = self.add(scope, title, content, "agent", conversation_id=conversation_id)
            return {"action": "saved", "note_id": n["id"], "title": n["title"], "scope": scope}

    # ---- routes ----
    @staticmethod
    def no_content(h) -> None:
        h.send_response(204)
        h.send_header("Content-Length", "0")
        h.end_headers()

    @staticmethod
    def read_body(h) -> tuple[object, list[dict] | None]:
        raw = h.body()
        try:
            return json.loads(raw or b"null"), None
        except ValueError:
            return None, [{"loc": ["body"], "msg": "JSON decode error", "type": "json_invalid"}]

    def handle(self, h, method: str, parts: list[str], query: dict) -> None:  # noqa: C901 - a router
        """`parts` start after /my/memory."""
        if not parts:
            if method == "GET":
                with self.lock:
                    return h.send_json(200, self.overview())
            if method == "DELETE":
                # parse_qs of the server drops `?scope=` (blank): read it again with blanks kept
                raw = parse_qs(urlsplit(h.path).query, keep_blank_values=True)
                with self.lock:
                    if "scope" in raw:
                        scope = raw["scope"][-1]
                        if scope_kind(scope) is None:
                            return h.detail(422, NO_SCOPE)
                        for nid in [k for k, n in self.notes.items() if n["scope"] == scope]:
                            del self.notes[nid]
                    else:
                        self.notes.clear()
                return self.no_content(h)
            return h.detail(405, "Method Not Allowed")
        if parts == ["settings"]:
            if method != "PUT":
                return h.detail(405, "Method Not Allowed")
            body, bad = self.read_body(h)
            errs = bad or shape_errors(body, SETTINGS_IN)
            if errs:
                return h.send_json(422, {"detail": errs})
            with self.lock:
                self.enabled = body["enabled"]
                return h.send_json(200, {"enabled": self.enabled})
        if parts == ["notes"]:
            if method != "POST":
                return h.detail(405, "Method Not Allowed")
            body, bad = self.read_body(h)
            errs = bad or shape_errors(body, NOTE_IN)
            if errs:
                return h.send_json(422, {"detail": errs})
            with self.lock:
                if not self.writable(body["scope"]):
                    return h.detail(422, NOT_WRITABLE)
                cleaned = clean_note(body["title"], body["content"])
                if isinstance(cleaned, str):
                    return h.detail(422, cleaned)
                if self.count(body["scope"]) >= MAX_NOTES:
                    return h.detail(409, FULL)
                n = self.add(body["scope"], *cleaned, "user")
                return h.send_json(201, self.note_out(n))
        if len(parts) == 2 and parts[0] == "notes":
            nid = parts[1]
            def find() -> dict | None:
                return self.notes.get(nid) if 0 < len(nid) <= NOTE_ID_MAX else None

            if method == "GET":
                with self.lock:
                    n = find()
                return h.send_json(200, self.note_out(n)) if n else h.detail(404, NO_NOTE)
            if method == "PUT":
                body, bad = self.read_body(h)
                errs = bad or shape_errors(body, NOTE_CHANGE)
                if errs:
                    return h.send_json(422, {"detail": errs})
                cleaned = clean_note(body["title"], body["content"])
                if isinstance(cleaned, str):
                    return h.detail(422, cleaned)
                with self.lock:
                    n = find()
                    if n is None:
                        return h.detail(404, NO_NOTE)
                    n.update(title=cleaned[0], content=cleaned[1], updated_by="user", updated_at=datetime.now(timezone.utc))
                    return h.send_json(200, self.note_out(n))
            if method == "DELETE":
                with self.lock:
                    n = find()
                    if n is None:
                        return h.detail(404, NO_NOTE)
                    self.notes.pop(n["id"], None)
                return self.no_content(h)
            return h.detail(405, "Method Not Allowed")
        return h.detail(404, "Not Found")
