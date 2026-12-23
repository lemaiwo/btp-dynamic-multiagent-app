"""Agent memory for the web chat fake server (``webchat_fake_server.py``).

TEST-ONLY, standard library only. Implements the "API contract" of
``docs/plans/2026-12-22-agent-memory.md`` with in-memory state:

- ``GET /my/memory`` -> ``{enabled, limits, scopes}`` (the shared scope first,
  always listed; then every agent scope that holds notes, ordered
  orchestrator, admin agents by name, personal agents by name; notes newest
  first; a scope whose agent is gone has ``exists: false``, and a deleted
  personal agent's ``name`` is null)
- ``GET|PUT|DELETE /my/memory/notes/{id}``, ``POST /my/memory/notes`` (201)
- ``DELETE /my/memory`` (everything) and ``DELETE /my/memory?scope=<scope>``
  (a well-formed scope without notes is 204)
- ``PUT /my/memory/settings`` ``{enabled: bool}`` -> ``{enabled}``

The title is made one line and counted in UTF-16 units, the content counted in
code points, as ``agents/webchat/memory_store.py`` does. Refusals use the
backend's texts as a string ``detail``: 404 ``No such note``, 409 ``This
memory is full (50 notes)``, 422 ``scope: not a memory you can write to``,
``scope: not a memory scope`` (the forget route), ``title: ...`` and
``content: ...``; a body of the wrong shape is FastAPI's ``detail[]`` list.
``save_from_turn`` is what the scripted turn calls when the agent "remembers"
something: it stores a note written by the agent and answers the ``memory``
event's data. Every note is invented demo data.
"""
# ruff: noqa: E501
from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

MAX_NOTES = 50
MAX_TITLE = 80
MAX_CONTENT = 4000
NO_NOTE = "No such note"
FULL = "This memory is full (50 notes)"
NO_SCOPE = "scope: not a memory scope"
NOT_WRITABLE = "scope: not a memory you can write to"
TITLE_RULE = "title: must be 1 to 80 characters on one line"
CONTENT_EMPTY = "content: must not be empty"
CONTENT_TOO_LONG = "content: must be at most 4,000 characters"
CONTENT_CONTROL = "content: control characters other than line feed and tab are not allowed"
SCOPE_RE = re.compile(r"^(shared|orchestrator|admin:[^\s\x00-\x1f\x7f]+|mine:[^\s\x00-\x1f\x7f]+)$")
TITLE_DROP = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff]")
CONTENT_BAD = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
KIND_ORDER = {"orchestrator": 0, "admin": 1, "mine": 2}


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def v_err(field: str, rule: str) -> dict:
    return {"loc": ["body", field], "msg": f"{field}: {rule}", "type": "value_error"}


def summary_of(content: str) -> str:
    first = next((line.strip() for line in content.splitlines() if line.strip()), "")
    return first if len(first) <= 120 else first[:119] + "\u2026"


class MemoryFake:
    """In-memory notes of the one signed-in user; `handle(h, method, parts, query)` serves one request.

    `resolve(scope) -> (kind, name, exists)` names an agent scope (the fake
    server's admin agents and personal agents).
    """

    def __init__(self, *, resolve: Callable[[str], tuple[str, str, bool]]) -> None:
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
        self.add("admin:retired-helper", "Old ticket queue", "Tickets went to the PLAT queue.", "agent", t - timedelta(days=40))

    def count(self, scope: str) -> int:
        return sum(1 for n in self.notes.values() if n["scope"] == scope)

    def note_out(self, n: dict) -> dict:
        return {"id": n["id"], "scope": n["scope"], "title": n["title"], "content": n["content"],
                "updated_at": iso(n["updated_at"]), "updated_by": n["updated_by"]}

    def scope_out(self, scope: str) -> dict:
        if scope == "shared":
            kind, name, exists = "shared", "About me", True
        else:
            kind, name, exists = self.resolve(scope)
        notes = sorted((n for n in self.notes.values() if n["scope"] == scope), key=lambda n: n["updated_at"], reverse=True)
        return {"scope": scope, "kind": kind, "name": name, "exists": exists,
                "notes": [{"id": n["id"], "title": n["title"], "summary": summary_of(n["content"]),
                           "updated_at": iso(n["updated_at"]), "updated_by": n["updated_by"]} for n in notes]}

    def overview(self) -> dict:
        # The backend's order: shared first, then orchestrator, admin agents by
        # name, personal agents by name (a gone one, whose name is null, last).
        others = [self.scope_out(s) for s in {n["scope"] for n in self.notes.values() if n["scope"] != "shared"}]
        others.sort(key=lambda o: (KIND_ORDER.get(o["kind"], 3), o["name"] is None, (o["name"] or "").lower(), o["scope"]))
        return {"enabled": self.enabled, "limits": {"notes": MAX_NOTES, "content": MAX_CONTENT, "title": MAX_TITLE},
                "scopes": [self.scope_out("shared")] + others}

    def save_from_turn(self, scope: str, title: str, content: str, conversation_id: str | None) -> dict | None:
        """The agent saves a note during a scripted turn: the `memory` event's data, or None when off or full."""
        with self.lock:
            if not self.enabled or self.count(scope) >= MAX_NOTES:
                return None
            n = self.add(scope, title, content, "agent", conversation_id=conversation_id)
            return {"action": "saved", "note_id": n["id"], "title": n["title"], "scope": scope}

    # ---- checks ----
    @staticmethod
    def shape_errors(body: object, keys: tuple[str, ...]) -> list[dict]:
        """FastAPI's 422 `detail[]` for a body of the wrong shape (missing or extra key, not text)."""
        if not isinstance(body, dict):
            return [{"loc": ["body"], "msg": "Input should be a valid dictionary", "type": "dict_type"}]
        errs = [{"loc": ["body", k], "msg": "Field required", "type": "missing"} for k in keys if k not in body]
        errs += [{"loc": ["body", k], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"} for k in body if k not in keys]
        errs += [{"loc": ["body", k], "msg": "Input should be a valid string", "type": "string_type"}
                 for k in keys if k in body and not isinstance(body[k], str)]
        return errs

    @staticmethod
    def clean_text(title: str, content: str) -> tuple[str, str] | str:
        """(title, content) as the backend stores them, or the backend's refusal text.

        The title is made one line (control and format characters out, whitespace
        collapsed) and counted in UTF-16 units; the content keeps line feeds and
        tabs and is counted in code points."""
        title = " ".join(TITLE_DROP.sub("", title).split())
        if not title or len(title.encode("utf-16-le", "surrogatepass")) // 2 > MAX_TITLE:
            return TITLE_RULE
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        if CONTENT_BAD.search(content):
            return CONTENT_CONTROL
        if not content.strip():
            return CONTENT_EMPTY
        if len(content) > MAX_CONTENT:
            return CONTENT_TOO_LONG
        return title, content

    def writable(self, scope: str) -> bool:
        return scope == "shared" or (bool(SCOPE_RE.match(scope)) and self.resolve(scope)[2])

    # ---- routes ----
    @staticmethod
    def no_content(h) -> None:
        h.send_response(204)
        h.send_header("Content-Length", "0")
        h.end_headers()

    def handle(self, h, method: str, parts: list[str], query: dict) -> None:  # noqa: C901 - a router
        """`parts` start after /my/memory."""
        if not parts:
            if method == "GET":
                with self.lock:
                    return h.send_json(200, self.overview())
            if method == "DELETE":
                scope = (query.get("scope", [""])[0] or "")
                with self.lock:
                    if scope:
                        if not SCOPE_RE.match(scope):
                            return h.detail(422, NO_SCOPE)
                        for nid in [k for k, n in self.notes.items() if n["scope"] == scope]:
                            del self.notes[nid]
                    else:
                        self.notes.clear()
                return self.no_content(h)
            return h.detail(405, "method not allowed")
        if parts == ["settings"] and method == "PUT":
            body = h.json_body()
            if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                return h.send_json(422, {"detail": [v_err("enabled", "must be true or false")]})
            with self.lock:
                self.enabled = body["enabled"]
                return h.send_json(200, {"enabled": self.enabled})
        if parts == ["notes"] and method == "POST":
            body = h.json_body()
            errs = self.shape_errors(body, ("scope", "title", "content"))
            if errs:
                return h.send_json(422, {"detail": errs})
            with self.lock:
                scope = body["scope"]
                if not self.writable(scope):
                    return h.detail(422, NOT_WRITABLE)
                cleaned = self.clean_text(body["title"], body["content"])
                if isinstance(cleaned, str):
                    return h.detail(422, cleaned)
                if self.count(scope) >= MAX_NOTES:
                    return h.detail(409, FULL)
                n = self.add(scope, *cleaned, "user")
                return h.send_json(201, self.note_out(n))
        if len(parts) == 2 and parts[0] == "notes":
            with self.lock:
                n = self.notes.get(parts[1])
            if n is None:
                return h.detail(404, NO_NOTE)
            if method == "GET":
                return h.send_json(200, self.note_out(n))
            if method == "PUT":
                body = h.json_body()
                errs = self.shape_errors(body, ("title", "content"))
                if errs:
                    return h.send_json(422, {"detail": errs})
                cleaned = self.clean_text(body["title"], body["content"])
                if isinstance(cleaned, str):
                    return h.detail(422, cleaned)
                with self.lock:
                    n.update(title=cleaned[0], content=cleaned[1], updated_by="user", updated_at=datetime.now(timezone.utc))
                    return h.send_json(200, self.note_out(n))
            if method == "DELETE":
                with self.lock:
                    self.notes.pop(n["id"], None)
                return self.no_content(h)
            return h.detail(405, "method not allowed")
        return h.detail(404, "not found")
