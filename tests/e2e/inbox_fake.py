"""The inbox part of the web chat's fake backend (``webchat_fake_server.py``).

TEST-ONLY, standard library only; nothing under ``agents/`` or ``app.py``
imports it. It answers ``GET /inbox`` (``templates/inbox.html``) and
``/inbox/api/*`` with the shapes, status codes and fixed texts of
``agents/inbox_routes.py`` (see ``.sdd/inbox/i1-report.md``), on in-memory
items:

- a waiting approval on the main line (a long text with markup in it, which
  must show as text),
- a waiting input in an item, with a question and a source block,
- a waiting approval that somebody else decides first: its decision answers
  409 ``This approval was already decided.`` and it turns ``approved``,
- a waiting approval whose expiry has passed: 409 ``This approval has expired.``,
- the same two for an input item, with the input texts: 409 ``This request
  was already answered or declined.`` / ``This request has expired.``,
- two decided items (an approved approval with a note, a declined input).

A decision changes the item's state (``approved`` / ``rejected``, the
answer and note kept, ``decided_by`` the fake principal). ``approver=False``
(``--not-approver``) answers 403 ``Approver scope required`` on every API
route, and the web chat's ``/me`` says ``approver: false``.
"""
# ruff: noqa: E501  -- seed strings and the route table are long on purpose, as in webchat_fake_server.py
from __future__ import annotations

import json
import re
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "templates" / "inbox.html"
ID_RE = re.compile(r"[0-9a-f-]{1,36}")
NOTE_MAX = 2000
ANSWER_MAX = 20000
# the 409 texts per kind (decide_or_refuse in agents/workflow_approval_routes.py)
APPROVAL_ALREADY_DECIDED = "This approval was already decided."
APPROVAL_EXPIRED = "This approval has expired."
INPUT_ALREADY_DECIDED = "This request was already answered or declined."
INPUT_EXPIRED = "This request has expired."
LIST_KEYS = ("id", "kind", "title", "workflow_name", "item_title", "status", "created_at",
             "expires_at", "decided_by", "decided_at", "resume_status")


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(timezone.utc).isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


APPROVAL_TEXT = """## From pay-run-builder
The payment run of 19 December pays 14 supplier invoices, 182,340.17 EUR in all.

| Supplier | Invoices | Amount |
| --- | --- | --- |
| Acme Rail Parts | 6 | 98,120.00 EUR |
| Northern Signals | 5 | 61,004.12 EUR |
| <script>alert('not markup')</script> | 3 | 23,216.05 EUR |

Two invoices are above the single-invoice limit of 25,000 EUR and were checked
against their purchase orders: both match.
""" + "\n".join(f"Line {i}: invoice 51000{i:02d}, due 2026-12-{(i % 28) + 1:02d}, approved by the buyer." for i in range(1, 41))


class InboxStore:
    def __init__(self, principal: str) -> None:
        self.lock = threading.Lock()
        self.principal = principal
        self.approver = True
        self.items: dict[str, dict] = {}
        self.seed()

    def _add(self, **row) -> None:
        base = {"item_title": None, "status": "waiting", "decided_by": None, "decided_at": None,
                "resume_status": None, "question": None, "note": None, "answer": None, "conflict": False}
        base.update(row)
        self.items[base["id"]] = base

    def seed(self) -> None:
        t = _now()
        question = "Which cost centre should invoice 4711 be booked on?\nGive the number only."
        self._add(id="0a1f0c2e-0001-4000-8000-000000000001", kind="approval", title="Release the payment run of 19 December",
                  workflow_name="Supplier payments", created_at=t - timedelta(hours=3, minutes=12),
                  expires_at=t + timedelta(days=5), text=APPROVAL_TEXT)
        self._add(id="0a1f0c2e-0002-4000-8000-000000000002", kind="input", title="Cost centre for invoice 4711",
                  workflow_name="Invoice intake", item_title="Invoice 4711 · Acme Rail Parts",
                  created_at=t - timedelta(minutes=40), expires_at=t + timedelta(days=2), question=question,
                  text=question + "\n\n## From read-invoice\nInvoice 4711 of Acme Rail Parts, 1,200.00 EUR, delivery to depot Schaerbeek.\nNo purchase order reference on the invoice.")
        self._add(id="0a1f0c2e-0003-4000-8000-000000000003", kind="approval", title="Merge PR 128: fix rounding in the VAT report",
                  workflow_name="Pull request review", item_title="PR 128", created_at=t - timedelta(days=1, hours=2),
                  expires_at=t + timedelta(days=6), text="## From pr-reviewer\nThe change rounds per line instead of per total. Tests pass.",
                  conflict=True)
        self._add(id="0a1f0c2e-0004-4000-8000-000000000004", kind="approval", title="Close the incident INC-2231",
                  workflow_name="Incident follow-up", item_title="INC-2231", created_at=t - timedelta(days=8),
                  expires_at=t - timedelta(hours=1), text="## From triage\nNo recurrence in seven days.")
        self._add(id="0a1f0c2e-0007-4000-8000-000000000007", kind="input", title="Delivery address for order 8812",
                  workflow_name="Order intake", item_title="Order 8812", created_at=t - timedelta(hours=5),
                  expires_at=t + timedelta(days=3), question="Which depot should order 8812 go to?",
                  text="Which depot should order 8812 go to?", conflict=True)
        self._add(id="0a1f0c2e-0008-4000-8000-000000000008", kind="input", title="Approver for the travel budget",
                  workflow_name="Travel requests", created_at=t - timedelta(days=9),
                  expires_at=t - timedelta(hours=2), question="Who approves the 2027 travel budget?",
                  text="Who approves the 2027 travel budget?")
        self._add(id="0a1f0c2e-0005-4000-8000-000000000005", kind="approval", title="Release the payment run of 12 December",
                  workflow_name="Supplier payments", created_at=t - timedelta(days=7, hours=3),
                  expires_at=t - timedelta(days=1), text="## From pay-run-builder\n9 invoices, 74,210.00 EUR.",
                  status="approved", decided_by="ann.peeters@example.org", decided_at=t - timedelta(days=7, hours=1),
                  note="Checked against the bank file.", resume_status="finished")
        self._add(id="0a1f0c2e-0006-4000-8000-000000000006", kind="input", title="Cost centre for invoice 4690",
                  workflow_name="Invoice intake", item_title="Invoice 4690 · Northern Signals",
                  created_at=t - timedelta(days=2), expires_at=t + timedelta(days=5), question="Which cost centre?",
                  text="Which cost centre?\n\n## From read-invoice\nInvoice 4690, 320.00 EUR.",
                  status="rejected", decided_by="bob.janssens@example.org", decided_at=t - timedelta(days=1, hours=20),
                  note="Not ours: forwarded to procurement.")

    # ---- views ----
    @staticmethod
    def list_row(r: dict) -> dict:
        out = {k: r[k] for k in LIST_KEYS}
        for k in ("created_at", "expires_at", "decided_at"):
            out[k] = _iso(out[k])
        return out

    def one(self, r: dict) -> dict:
        return {**self.list_row(r), "text": r["text"], "question": r["question"], "note": r["note"], "answer": r["answer"]}

    def listing(self, status: str) -> list[dict]:
        rows = [r for r in self.items.values()
                if status == "all" or (status == "waiting") == (r["status"] == "waiting")]
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return [self.list_row(r) for r in rows[:200]]


def _bad_chars(s: str, *, fmt: bool) -> bool:
    for ch in s:
        cat = unicodedata.category(ch)
        if ch in "\n\t":
            continue
        if cat in ("Cc", "Cs") or (fmt and cat in ("Cf", "Zl", "Zp")):
            return True
    return False


def decision_refusal(body) -> tuple[int, str] | None:
    """The body checks of agents/workflow_approval_routes.read_decision_body, in order."""
    if not isinstance(body, dict):
        return 422, "The body must be a JSON object"
    if "decision" not in body or set(body) - {"decision", "note", "answer"}:
        return 422, "The body must hold decision and, optionally, note and answer, and nothing else"
    decision = body["decision"]
    if decision not in ("approve", "reject", "answer"):
        return 422, "decision must be approve, reject or answer"
    note = body.get("note")
    if note is not None:
        if not isinstance(note, str):
            return 422, "note: must be text"
        if len(note) > NOTE_MAX:
            return 422, "note: must be at most 2,000 characters"
        if _bad_chars(note, fmt=False):
            return 422, "note: must not hold control characters other than line feeds and tabs"
    answer = body.get("answer")
    if decision == "answer" and answer is None:
        return 422, "answer: required with the decision answer"
    if decision != "answer" and answer is not None:
        return 422, "answer: only with the decision answer"
    if answer is not None:
        if not isinstance(answer, str):
            return 422, "answer: must be text"
        if not 1 <= len(answer) <= ANSWER_MAX:
            return 422, "answer: must be 1 to 20,000 characters"
        if answer != answer.strip():
            return 422, "answer: must not begin or end with whitespace"
        if _bad_chars(answer, fmt=True):
            return 422, "answer: must not hold control or format characters other than line feeds and tabs"
    return None


def handle(handler, store: InboxStore, method: str) -> bool:
    """Answer an /inbox request on ``handler`` (the fake server's request handler); False if not ours."""
    url = urlsplit(handler.path)
    path = url.path
    if path == "/inbox" and method == "GET":
        handler.send_bytes(200, TEMPLATE.read_bytes(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
        return True
    if not path.startswith("/inbox/api/"):
        return False
    parts = [p for p in path[len("/inbox/api/"):].split("/") if p]
    if not handler.ajax():
        return True
    if not store.approver:
        handler.detail(403, "Approver scope required")
        return True
    with store.lock:
        if parts == ["me"] and method == "GET":
            return _send(handler, 200, {"principal": store.principal, "admin": False})
        if parts == ["count"] and method == "GET":
            return _send(handler, 200, {"waiting": sum(1 for r in store.items.values() if r["status"] == "waiting")})
        if parts == ["items"] and method == "GET":
            status = (parse_qs(url.query).get("status", ["waiting"])[0] or "waiting")
            if status not in ("waiting", "decided", "all"):
                return _send(handler, 422, {"detail": "status must be waiting, decided or all"})
            return _send(handler, 200, store.listing(status))
        if len(parts) in (2, 3) and parts[0] == "items":
            iid = parts[1]
            if not ID_RE.fullmatch(iid):
                return _send(handler, 404, {"detail": "Approval not found"})
            if len(parts) == 2 and method == "GET":
                r = store.items.get(iid)
                return _send(handler, 200, store.one(r)) if r else _send(handler, 404, {"detail": "Approval not found"})
            if len(parts) == 3 and parts[2] == "decision" and method == "POST":
                return _decide(handler, store, iid)
    handler.detail(404, "not found")
    return True


def _send(handler, status: int, payload) -> bool:
    handler.send_json(status, payload)
    return True


def _decide(handler, store: InboxStore, iid: str) -> bool:
    raw = handler.body()
    if len(raw) > 16384:
        return _send(handler, 413, {"detail": "The request body is larger than 16 KB"})
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        body = None
    refused = decision_refusal(body)
    if refused:
        return _send(handler, refused[0], {"detail": refused[1]})
    r = store.items.get(iid)
    if r is None:
        return _send(handler, 404, {"detail": "Approval not found"})
    decision = body["decision"]
    if r["kind"] == "input" and decision == "approve":
        return _send(handler, 422, {"detail": "An input step takes the decision answer or reject"})
    if r["kind"] == "approval" and decision == "answer":
        return _send(handler, 422, {"detail": "An approval step takes the decision approve or reject"})
    t = _now()
    if r["status"] == "waiting" and r["conflict"]:
        r.update(status="approved", decided_by="someone.else@example.org", decided_at=t - timedelta(seconds=30),
                 resume_status="running", conflict=False)
    is_input = r["kind"] == "input"
    if r["status"] == "waiting" and r["expires_at"] is not None and r["expires_at"] <= t:
        r.update(status="expired", decided_at=t)
        return _send(handler, 409, {"detail": INPUT_EXPIRED if is_input else APPROVAL_EXPIRED})
    if r["status"] != "waiting":
        return _send(handler, 409, {"detail": INPUT_ALREADY_DECIDED if is_input else APPROVAL_ALREADY_DECIDED})
    note = body.get("note") or None
    r.update(status="rejected" if decision == "reject" else "approved", decided_by=store.principal, decided_at=t,
             note=note, answer=body.get("answer") if decision == "answer" else None,
             resume_status=None if decision == "reject" else "running")
    return _send(handler, 200, store.one(r))
