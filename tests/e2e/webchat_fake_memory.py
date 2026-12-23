"""Agent memory for the web chat fake server (``webchat_fake_server.py``).

TEST-ONLY, standard library only. Implements the "API contract" of
``docs/plans/2026-12-22-agent-memory.md`` with in-memory state:

- ``GET /my/memory`` -> ``{enabled, limits, scopes}`` (the shared scope first,
  always listed; then every agent scope that holds notes; a scope whose agent
  is gone has ``exists: false``)
- ``GET|PUT|DELETE /my/memory/notes/{id}``, ``POST /my/memory/notes`` (201)
- ``DELETE /my/memory`` (everything) and ``DELETE /my/memory?scope=<scope>``
- ``PUT /my/memory/settings`` ``{enabled: bool}`` -> ``{enabled}``

The title is counted in UTF-16 units and the content in code points, as
``agents/webchat/memory_store.py`` counts. Refusals use the contract's texts: 404 ``No such note``, 409 ``This memory is
full (50 notes)``, FastAPI-shaped 422s that name the field and never the value.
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
SCOPE_RE = re.compile(r"^(shared|orchestrator|admin:[^\s]{1,128}|mine:[^\s]{1,128})$")
TITLE_BAD = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
CONTENT_BAD = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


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
        others = sorted({n["scope"] for n in self.notes.values() if n["scope"] != "shared"},
                        key=lambda s: (s != "orchestrator", s.lower()))
        return {"enabled": self.enabled, "limits": {"notes": MAX_NOTES, "content": MAX_CONTENT, "title": MAX_TITLE},
                "scopes": [self.scope_out("shared")] + [self.scope_out(s) for s in others]}

    def save_from_turn(self, scope: str, title: str, content: str, conversation_id: str | None) -> dict | None:
        """The agent saves a note during a scripted turn: the `memory` event's data, or None when off or full."""
        with self.lock:
            if not self.enabled or self.count(scope) >= MAX_NOTES:
                return None
            n = self.add(scope, title, content, "agent", conversation_id=conversation_id)
            return {"action": "saved", "note_id": n["id"], "title": n["title"], "scope": scope}

    # ---- checks ----
    @staticmethod
    def check_text(body: dict) -> list[dict]:
        errs = []
        title, content = body.get("title"), body.get("content")
        if not isinstance(title, str) or not title.strip() or len(title.encode("utf-16-le")) // 2 > MAX_TITLE or TITLE_BAD.search(title):
            errs.append(v_err("title", f"must be one line of 1 to {MAX_TITLE} characters"))
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_CONTENT or CONTENT_BAD.search(content):
            errs.append(v_err("content", f"must be 1 to {MAX_CONTENT:,} characters"))
        return errs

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
                            return h.send_json(422, {"detail": [{"loc": ["query", "scope"], "msg": "scope: not a memory scope", "type": "value_error"}]})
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
            errs = []
            scope = body.get("scope")
            if not isinstance(scope, str) or not SCOPE_RE.match(scope):
                errs.append(v_err("scope", "not a memory scope"))
            errs += self.check_text(body)
            if errs:
                return h.send_json(422, {"detail": errs})
            with self.lock:
                if scope != "shared" and not self.resolve(scope)[2]:
                    return h.send_json(422, {"detail": [v_err("scope", "not a memory scope")]})
                if self.count(scope) >= MAX_NOTES:
                    return h.detail(409, FULL)
                n = self.add(scope, body["title"], body["content"], "user")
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
                errs = self.check_text(body)
                if errs:
                    return h.send_json(422, {"detail": errs})
                with self.lock:
                    n.update(title=body["title"], content=body["content"], updated_by="user", updated_at=datetime.now(timezone.utc))
                    return h.send_json(200, self.note_out(n))
            if method == "DELETE":
                with self.lock:
                    self.notes.pop(n["id"], None)
                return self.no_content(h)
            return h.detail(405, "method not allowed")
        return h.detail(404, "not found")
