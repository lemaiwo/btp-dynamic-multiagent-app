"""Dashboards for the web chat fake server (``webchat_fake_server.py``).

TEST-ONLY, standard library only. A reading of the binding contract of
release 2.68.0 ("Routes", "Layout version 2", "Conversion of a chat
dashboard"), not a recording of ``agents/webchat/dashboard_routes.py``:
in-memory dashboards of the one signed-in user, every route with its
refusal texts and statuses in the contract's order:

- ``GET /my/dashboards`` -> ``[Summary]``, newest ``updated_at`` first.
- ``GET /my/dashboards/agents`` -> the agents the caller may pick (resolvable
  at the caller's tier and without a refresh problem), admin by name, then
  personal by name. ``REFRESH_BLOCKED`` names the admin agents that "can
  write" here; a personal agent that consults one is blocked too, and so is
  one that consults no admin agent that exists here (``NO_CONSULT``, as
  ``dashboard_rules.agent_problem``: every admin agent of the fake counts as
  chat-usable).
- ``POST /my/dashboards/from-file``: 413, shape 422, 404 ``No such file``,
  422 ``The file is not a dashboard``, the field rules, 422 ``Unknown
  agent``, 422 ``This agent cannot refresh dashboards: <rule>``, 422 ``You
  can have at most 50 dashboards``; 201 with snapshot 0 (the file's data,
  converted as ``convert_v1`` does; ``last_refresh_status`` stays ``never``).
- ``GET|PATCH|DELETE /my/dashboards/{id}`` (PATCH: 413, shape, 404, 409 on a
  stale ``expected_updated_at``, the widget permutation, field rules, agent).
- ``POST .../{id}/refresh`` (404, 403, 429 at two running refreshes, 409)
  and ``GET .../{id}/status``. The refresh is scripted: the first three
  status polls answer ``refreshing``, the fourth ends it, ``ok`` with a new
  snapshot, or ``failed`` with the code the refresh prompt's first word names
  (``fail:<code>``; an unknown code is ``run_failed``). A GET never advances
  or starts a refresh.

Off (``--no-dashboards``): every route 404 ``Not Found``, ``/me`` says
``dashboards: false``. Seeded: "Team workload", every widget type of layout
version 2. With ``FAKE_DASHBOARD_STATES=1`` in the environment (or
``states=True``) two more: "Failed refresh" (its last refresh failed with
``sign_in_needed``, and so does every refresh of it: its prompt starts with
``fail:sign_in_needed``) and "From a newer version" (a stored layout this
version cannot read: GET and PATCH answer 422 ``This dashboard cannot be
shown in this version.``, as the real routes do). Timestamps are ISO with
``+00:00``, as the real routes answer them. Every name and number is
invented demo data.
"""
# ruff: noqa: E501
from __future__ import annotations

import copy
import json
import os
import re
import threading
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

DASHBOARD_TYPE = "application/vnd.sap-btp-agent.dashboard+json"
MAX_DASHBOARDS = 50
MAX_SNAPSHOTS = 10
MAX_REFRESH_PER_USER = 2
STALE_LOCK_SECONDS = 360
BODY_MAX = 64 * 1024
REFRESH_PROMPT_MAX = 4000
POLLS_RUNNING = 3
ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CODES = {"sign_in_needed", "agent_unavailable", "invalid_data", "no_result", "timeout", "model_unavailable",
         "run_failed", "interrupted", "canceled"}
# admin agents of the fake that "can write": not offered, refused at save
REFRESH_BLOCKED = {"btp-admin": "it can write, send or approve"}
CONSULT_BLOCKED = "an agent it consults can write, send or approve"
# agents/webchat/dashboard_rules.NO_CONSULT: a personal agent with no available consult has no tool in a refresh
NO_CONSULT = "it consults no agent that is available"

NOT_FOUND = "No such dashboard"
FILE_NOT_FOUND = "No such file"
TOO_LARGE = "The request body is larger than 64 KB"
NOT_A_DASHBOARD = "The file is not a dashboard"
TOO_MANY_COLUMNS = "This dashboard has too many columns to be saved"
UNREADABLE = "This dashboard cannot be shown in this version."
MAX_CONVERTED_COLUMNS = 200  # the real one is the data contract's 200 properties; a column count is close enough here
UNKNOWN_AGENT = "Unknown agent"
CANNOT_REFRESH = "This agent cannot refresh dashboards: "
TOO_MANY = "You can have at most 50 dashboards"
CHANGED = "The dashboard was changed meanwhile: reload it"
WIDGETS_RULE = "widgets: must list every widget once"
TITLE_RULE = "title: must be 1 to 120 characters on one line"
DESCRIPTION_RULE = "description: must be at most 300 characters on one line"
PROMPT_LENGTH = "refresh_prompt: must be 1 to 4,000 characters"
PROMPT_CONTROL = "refresh_prompt: control characters other than line feed and tab are not allowed"
STALE_RULE = "stale_after_minutes: must be a whole number from 5 to 10,080"
ADVANCED = "Advanced access needs the developer role"
BUSY = "Too many refreshes are running: try again in a moment"
RUNNING = "A refresh is already running"


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(timezone.utc).isoformat()


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def one_line(text: str) -> str:
    """``agents.webchat.store.one_line``: no control, format or separator characters, whitespace collapsed."""
    kept = "".join(" " if unicodedata.category(ch) in ("Cc", "Zl", "Zp") else ch
                   for ch in text if unicodedata.category(ch) not in ("Cf", "Cs", "Co", "Cn"))
    return " ".join(kept.split())


# ---- the request body: FastAPI's detail[] for a body of the wrong shape ----
class F:
    """One field of a pydantic model (``extra="forbid"``, strict types)."""

    def __init__(self, typ=str, *, req: bool = False, max_len: int | None = None, nullable: bool = False,
                 lit: tuple[str, ...] | None = None, items: dict | None = None) -> None:
        self.typ, self.req, self.max_len, self.nullable, self.lit, self.items = typ, req, max_len, nullable, lit, items


def _err(loc: list, msg: str, typ: str) -> dict:
    return {"loc": loc, "msg": msg, "type": typ}


def shape_errors(body: object, fields: dict[str, F], loc: list | None = None) -> list[dict]:
    loc = loc or ["body"]
    if not isinstance(body, dict):
        return [_err(loc, "Input should be a valid dictionary or object to extract fields from", "model_attributes_type")]
    errs: list[dict] = []
    for name, f in fields.items():
        at = loc + [name]
        if name not in body:
            if f.req:
                errs.append(_err(at, "Field required", "missing"))
            continue
        v = body[name]
        if v is None and f.nullable:
            continue
        if f.lit is not None:
            if v not in f.lit:
                errs.append(_err(at, "Input should be " + " or ".join(repr(x) for x in f.lit), "literal_error"))
        elif f.typ is bool and not isinstance(v, bool):
            errs.append(_err(at, "Input should be a valid boolean", "bool_type"))
        elif f.typ is int and (isinstance(v, bool) or not isinstance(v, int)):
            errs.append(_err(at, "Input should be a valid integer", "int_type"))
        elif f.typ is str and not isinstance(v, str):
            errs.append(_err(at, "Input should be a valid string", "string_type"))
        elif f.typ is str and f.max_len is not None and len(v) > f.max_len:
            errs.append(_err(at, f"String should have at most {f.max_len} characters", "string_too_long"))
        elif f.typ is list:
            if not isinstance(v, list):
                errs.append(_err(at, "Input should be a valid list", "list_type"))
            else:
                for i, item in enumerate(v):
                    errs += shape_errors(item, f.items or {}, at + [i])
    errs += [_err(loc + [k], "Extra inputs are not permitted", "extra_forbidden") for k in body if k not in fields]
    return errs


FROM_FILE = {"file_id": F(req=True, max_len=36), "title": F(), "agent_ref": F(req=True, max_len=80),
             "refresh_prompt": F(req=True), "refresh_mode": F(lit=("manual", "on_open")), "stale_after_minutes": F(int)}
PATCH = {"expected_updated_at": F(req=True), "title": F(), "description": F(nullable=True),
         "widgets": F(list, items={"id": F(req=True), "hidden": F(bool, req=True)}), "refresh_prompt": F(),
         "refresh_mode": F(lit=("manual", "on_open")), "stale_after_minutes": F(int), "agent_ref": F(max_len=80)}


def field_rules(body: dict) -> tuple[dict, str | None]:
    """The cleaned values of the given fields, or the first refusal (title, description, prompt, minutes)."""
    out: dict = {}
    if "title" in body:
        title = one_line(body["title"])
        if not title or utf16_units(title) > 120:
            return out, TITLE_RULE
        out["title"] = title
    if "description" in body:
        desc = one_line(body["description"]) if body["description"] is not None else ""
        if utf16_units(desc) > 300:
            return out, DESCRIPTION_RULE
        out["description"] = desc or None
    if "refresh_prompt" in body:  # the real order: the length first, then the control characters
        text = body["refresh_prompt"].replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip() or len(text) > REFRESH_PROMPT_MAX:
            return out, PROMPT_LENGTH
        if any(ch not in "\n\t" and unicodedata.category(ch) in ("Cc", "Cs") for ch in text):
            return out, PROMPT_CONTROL
        out["refresh_prompt"] = text
    if "stale_after_minutes" in body:
        if not 5 <= body["stale_after_minutes"] <= 10080:
            return out, STALE_RULE
        out["stale_after_minutes"] = body["stale_after_minutes"]
    if "refresh_mode" in body:
        out["refresh_mode"] = body["refresh_mode"]
    return out, None


# ---- convert_v1: a chat dashboard (addendum i) as layout version 2 and its data ----
def convert_v1(spec: dict) -> tuple[dict, dict]:
    """(layout, data) as ``dashboard_layout.convert_v1`` reads the contract (the data contract is left out)."""
    widgets, data = [], {}
    for i, w in enumerate(spec["widgets"]):
        wid = f"w{i}"
        base = {"id": wid, "type": w["type"], "title": w["title"], "size": w.get("size", 1), "hidden": False}
        if w.get("note"):
            base["note"] = w["note"]
        if w["type"] == "kpi":
            data[wid] = {"value": w["value"]} | ({"delta": w["delta"]} if "delta" in w else {}) \
                | ({"trend": list(w["trend"])} if w.get("trend") else {})
            base |= {"value": f"{wid}.value", "format": "number"}
            if w.get("unit"):
                base["unit"] = w["unit"]
            if "delta" in w:
                base["delta"] = f"{wid}.delta"
            for key in ("delta_label", "better"):
                if w.get(key):
                    base[key] = w[key]
            if w.get("trend"):
                base["trend"] = f"{wid}.trend"
            widgets.append(base)
            continue
        cols = w["data"]["columns"]
        rows = [{f"c{k}": cell for k, cell in enumerate(row)} for row in w["data"]["rows"]]
        data[wid] = rows
        if w["type"] == "table":
            def numeric(k: int) -> bool:
                return all(r[f"c{k}"] is None or (isinstance(r[f"c{k}"], (int, float)) and not isinstance(r[f"c{k}"], bool)) for r in rows)
            base |= {"items": wid, "columns": [{"label": c, "path": f"c{k}", "format": "number" if numeric(k) else "text"}
                                               for k, c in enumerate(cols)]}
        else:
            base |= {"items": wid, "x": f"c{cols.index(w['x'])}", "x_label": w["x"],
                     "y": [{"label": y, "path": f"c{cols.index(y)}"} for y in w["y"]], "format": w.get("format", "number")}
            if w["type"] in ("bar", "area"):
                base["stacked"] = bool(w.get("stacked"))
            if w.get("unit"):
                base["unit"] = w["unit"]
        widgets.append(base)
    layout = {"version": 2, "title": spec["title"], "widgets": widgets}
    if spec.get("description"):
        layout["description"] = spec["description"]
    return layout, data


def parse_v1(raw: bytes) -> dict | None:
    """The spec of a stored chat dashboard file, or None when it does not read as one."""
    try:
        spec = json.loads(raw)
    except ValueError:
        return None
    ok = isinstance(spec, dict) and isinstance(spec.get("title"), str) and isinstance(spec.get("widgets"), list) \
        and 1 <= len(spec["widgets"]) <= 12 and all(isinstance(w, dict) and isinstance(w.get("type"), str) for w in spec["widgets"])
    return spec if ok else None


def converted_columns(spec: dict) -> int:
    """How many columns a conversion makes: every column of a table or chart block, three per kpi."""
    return sum(3 if w.get("type") == "kpi" else len((w.get("data") or {}).get("columns") or []) for w in spec["widgets"])


def nudged(data: dict, n: int) -> dict:
    """A new snapshot of a converted dashboard: every kpi value moved by n."""
    out = copy.deepcopy(data)
    for v in out.values():
        if isinstance(v, dict) and isinstance(v.get("value"), (int, float)) and not isinstance(v.get("value"), bool):
            v["value"] = v["value"] + n
    return out


# ---- the seeded dashboard: every widget type of layout version 2 ----
TEAM_LAYOUT = {"version": 2, "title": "Team workload", "description": "Open work of the platform team, this week.", "widgets": [
    {"id": "open_tasks", "type": "kpi", "title": "Open tasks", "size": 1, "hidden": False, "value": "totals.open", "format": "number",
     "delta": "totals.open_delta", "delta_label": "vs last week", "better": "lower", "trend": "totals.open_trend"},
    {"id": "hours", "type": "kpi", "title": "Hours booked", "size": 1, "hidden": False, "value": "totals.hours", "format": "hours"},
    {"id": "per_person", "type": "bar", "title": "Tasks per person", "size": 2, "hidden": False, "items": "people", "x": "name",
     "x_label": "Person", "y": [{"label": "Open", "path": "open"}, {"label": "Done", "path": "done"}], "stacked": True, "format": "number"},
    {"id": "weekly_hours", "type": "line", "title": "Hours per week", "size": 1, "hidden": False, "items": "weeks", "x": "week",
     "y": [{"label": "Booked", "path": "booked"}, {"label": "Planned", "path": "planned"}], "unit": "h", "format": "number"},
    {"id": "tickets", "type": "area", "title": "Tickets per day", "size": 1, "hidden": False, "items": "days", "x": "day",
     "y": [{"label": "New", "path": "new"}, {"label": "Closed", "path": "closed"}], "stacked": False, "format": "number"},
    {"id": "projects", "type": "pie", "title": "Hours by project", "size": 1, "hidden": False, "items": "projects", "x": "name",
     "y": [{"label": "Hours", "path": "hours"}], "unit": "h", "format": "number"},
    {"id": "estimates", "type": "scatter", "title": "Estimate against actual", "size": 1, "hidden": False, "items": "tasks",
     "x": "estimate", "x_label": "Estimate (h)", "y": [{"label": "Actual (h)", "path": "actual"}], "format": "number",
     "note": "Tasks closed in the last four weeks."},
    {"id": "overdue", "type": "table", "title": "Overdue tasks", "size": 2, "hidden": False, "items": "overdue",
     "columns": [{"label": "Task", "path": "title", "format": "text"}, {"label": "Owner", "path": "owner", "format": "text"},
                 {"label": "Due", "path": "due", "format": "date"}, {"label": "Days late", "path": "days_late", "format": "number"},
                 {"label": "Done", "path": "progress", "format": "percent"}]},
    {"id": "blocked", "type": "list", "title": "Blocked items", "size": 1, "hidden": False, "items": "blocked",
     "fields": {"title": "title", "subtitle": "owner", "tag": "status", "detail": "reason"},
     "tag_colors": {"Blocked": "red", "Waiting": "orange", "Review": "blue"}},
    {"id": "meetings", "type": "agenda", "title": "This week", "size": 1, "hidden": False, "items": "meetings",
     "fields": {"start": "start", "end": "end", "title": "title", "tag": "kind", "detail": "room"},
     "tag_colors": {"Planning": "green", "Review": "blue", "Incident": "red"},
     "expand": [{"label": "Attendees", "path": "attendees"}, {"label": "Agenda", "path": "agenda"}]},
    {"id": "summary", "type": "text", "title": "Summary", "size": 2, "hidden": False, "value": "summary"},
    {"id": "how_to", "type": "text", "title": "How to read this", "size": 1, "hidden": True,
     "text": "Open tasks counts every task not closed.\nHours are booked hours of the current week."},
]}
PEOPLE = ["Ana", "Ben", "Chloé", "Dev", "Eli"]


def team_data(n: int) -> dict:
    """The data of "Team workload" after refresh n (n = 0 is the seed)."""
    t = now().replace(minute=0, second=0, microsecond=0)
    monday = (t - timedelta(days=t.weekday())).replace(hour=0)
    opened = [7 + (i * 3 + n) % 5 for i in range(len(PEOPLE))]
    return {
        "totals": {"open": sum(opened), "open_delta": -2 + n % 3, "open_trend": [41, 38, 36, 37, 34, sum(opened)], "hours": 142.5 + n},
        "people": [{"name": p, "open": o, "done": 4 + (i + n) % 4} for i, (p, o) in enumerate(zip(PEOPLE, opened))],
        "weeks": [{"week": f"W{w}", "booked": 150 + (w * 7 + n) % 25, "planned": 160} for w in range(45, 52)],
        "days": [{"day": (monday + timedelta(days=d)).date().isoformat(), "new": 5 + (d + n) % 4, "closed": 4 + (d * 2) % 5} for d in range(5)],
        "projects": [{"name": "Portal", "hours": 52}, {"name": "Integration", "hours": 38 + n}, {"name": "Support", "hours": 31},
                     {"name": "Upgrades", "hours": 21}],
        "tasks": [{"estimate": e, "actual": round(e * (0.8 + (k % 5) / 10), 1)} for k, e in enumerate([2, 3, 5, 8, 4, 6, 1, 13, 3, 5])],
        "overdue": [{"title": "Renew the test certificate", "owner": "Ben", "due": (t - timedelta(days=3)).date().isoformat(), "days_late": 3, "progress": 60},
                    {"title": "Review the role collections", "owner": "Chloé", "due": (t - timedelta(days=1)).date().isoformat(), "days_late": 1, "progress": 25},
                    {"title": "Clean up unused destinations", "owner": None, "due": None, "days_late": None, "progress": None}],
        "blocked": [{"title": "Upgrade the portal theme", "owner": "Dev", "status": "Blocked", "reason": "Waiting for the design review."},
                    {"title": "Move the job schedules", "owner": "Ana", "status": "Waiting", "reason": None},
                    {"title": "New mail template", "owner": "Eli", "status": "Review", "reason": "Draft ready, two comments open."}],
        "meetings": [{"start": iso(monday + timedelta(hours=9)), "end": iso(monday + timedelta(hours=10)), "title": "Sprint planning",
                      "kind": "Planning", "room": "Room 2", "attendees": "Ana, Ben, Chloé, Dev, Eli", "agenda": "Goals, capacity, risks."},
                     {"start": iso(monday + timedelta(days=2, hours=14)), "end": None, "title": "Architecture review",
                      "kind": "Review", "room": "Online", "attendees": "Chloé, Dev", "agenda": None},
                     {"start": iso(monday + timedelta(days=4, hours=11)), "end": iso(monday + timedelta(days=4, hours=11, minutes=30)),
                      "title": "Incident follow-up", "kind": "Incident", "room": None, "attendees": "Ben, Eli", "agenda": "Root cause and actions."}],
        "summary": [f"{sum(opened)} tasks are open; two are overdue.", "Integration took more hours than planned this week."],
    }


class DashboardFake:
    """In-memory dashboards of the one signed-in user; `handle(h, method, parts)` serves one request.

    `store` is the fake server's Store (its `files` and `my_agents`, `tier_of`),
    `admin_agents` its admin catalogue, `developer()` whether the caller has
    the developer role (advanced access).
    """

    def __init__(self, *, store, admin_agents: list[dict], developer: Callable[[], bool], on: bool = True,
                 states: bool | None = None) -> None:
        self.store, self.admin_agents, self.developer, self.on = store, admin_agents, developer, on
        self.lock = threading.RLock()
        self.rows: dict[str, dict] = {}
        self.seed()
        if states if states is not None else os.environ.get("FAKE_DASHBOARD_STATES") == "1":
            self.seed_states()

    # ---- data ----
    def seed(self) -> None:
        t = now() - timedelta(hours=2)
        row = self.new_row("Team workload", "admin:entitlement-analyst", "basic",
                           "Show the open work of the platform team this week: tasks per person, overdue and blocked items, and the meetings.",
                           TEAM_LAYOUT, team_data(0), at=t)
        row.update(description=TEAM_LAYOUT["description"], last_refresh_status="ok", last_refreshed_at=t, make=team_data)

    def seed_states(self) -> None:
        """The two pages a browser check needs: a failed refresh and a layout of a newer version."""
        t = now() - timedelta(hours=5)
        failed = self.new_row("Failed refresh", "admin:entitlement-analyst", "basic",
                              "fail:sign_in_needed Show the open work of the platform team this week.",
                              TEAM_LAYOUT, team_data(0), at=t)
        failed.update(description="Its last refresh needed a new sign-in.", last_refresh_status="failed",
                      last_refresh_error="sign_in_needed", last_refreshed_at=t - timedelta(days=1), make=team_data)
        newer = self.new_row("From a newer version", "admin:entitlement-analyst", "basic", "Show the team workload.",
                             TEAM_LAYOUT, team_data(0), at=t - timedelta(minutes=5))
        newer.update(description=None, unreadable=True, last_refresh_status="ok", last_refreshed_at=t)

    def new_row(self, title: str, agent_ref: str, access: str, prompt: str, layout: dict, data: dict, *,
                at: datetime | None = None, mode: str = "manual", stale: int = 60) -> dict:
        t = at or now()
        row = {"id": str(uuid.uuid4()), "title": title, "description": layout.get("description"), "agent_ref": agent_ref,
               "access": access, "refresh_prompt": prompt, "layout": copy.deepcopy(layout), "revision": 1,
               "refresh_mode": mode, "stale_after_minutes": stale, "refresh_status": "idle", "refresh_started_at": None,
               "polls": 0, "refreshes": 0, "last_refreshed_at": None, "last_refresh_status": "never", "last_refresh_error": None,
               "snapshots": [{"id": str(uuid.uuid4()), "created_at": t, "data": data}], "created_at": t, "updated_at": t, "make": None}
        self.rows[row["id"]] = row
        return row

    def resolve(self, ref: object, access: str) -> tuple[bool, str | None, str | None]:
        """(resolvable at `access`, name, tier) of an admin:<name> or mine:<id> ref."""
        if not isinstance(ref, str):
            return False, None, None
        if ref.startswith("admin:"):
            a = next((x for x in self.admin_agents if x["name"] == ref[6:]), None)
            if a is None:
                return False, ref[6:], None
            return a["tier"] == "basic" or access == "advanced", a["name"], a["tier"]
        if ref.startswith("mine:"):
            a = self.store.my_agents.get(ref[5:])
            if a is None:
                return False, None, None
            tier = self.store.tier_of(a)
            return tier == "basic" or access == "advanced", a["name"], tier
        return False, None, None

    def problem(self, ref: str) -> str | None:
        if ref.startswith("admin:"):
            return REFRESH_BLOCKED.get(ref[6:])
        a = self.store.my_agents.get(ref[5:]) if ref.startswith("mine:") else None
        if not a:
            return None
        consults = a.get("consults") or []
        if not consults:
            return NO_CONSULT
        if any(c in REFRESH_BLOCKED for c in consults):
            return CONSULT_BLOCKED
        known = {x["name"] for x in self.admin_agents}
        if not any(c in known for c in consults):
            return NO_CONSULT
        return None

    def caller_access(self) -> str:
        return "advanced" if self.developer() else "basic"

    def choose_agent(self, ref: str) -> tuple[str | None, str | None]:
        """(the dashboard's access, None) for a ref the caller may pick, else (None, refusal)."""
        ok, _, tier = self.resolve(ref, self.caller_access())
        if not ok:
            return None, UNKNOWN_AGENT
        rule = self.problem(ref)
        if rule:
            return None, CANNOT_REFRESH + rule
        return ("advanced" if tier == "advanced" else "basic"), None

    def pickable(self) -> list[dict]:
        access = self.caller_access()
        out = []
        for a in sorted(self.admin_agents, key=lambda x: x["name"].casefold()):
            ref = f"admin:{a['name']}"
            if self.resolve(ref, access)[0] and self.problem(ref) is None:
                out.append({"ref": ref, "name": a["name"], "kind": "admin", "tier": a["tier"]})
        for a in sorted(self.store.my_agents.values(), key=lambda x: x["name"].casefold()):
            ref = f"mine:{a['id']}"
            if self.resolve(ref, access)[0] and self.problem(ref) is None:
                out.append({"ref": ref, "name": a["name"], "kind": "mine", "tier": self.store.tier_of(a)})
        return out

    def running(self, row: dict, at: datetime) -> bool:
        return row["refresh_status"] == "running" and row["refresh_started_at"] >= at - timedelta(seconds=STALE_LOCK_SECONDS)

    def summary(self, row: dict) -> dict:
        ok, name, _ = self.resolve(row["agent_ref"], row["access"])
        return {"id": row["id"], "title": row["title"], "description": row["description"],
                "agent": {"ref": row["agent_ref"], "name": name, "usable": ok and self.problem(row["agent_ref"]) is None},
                "refresh_mode": row["refresh_mode"], "refreshing": row["refresh_status"] == "running",
                "last_refreshed_at": iso(row["last_refreshed_at"]), "last_refresh_status": row["last_refresh_status"],
                "last_refresh_error": row["last_refresh_error"], "updated_at": iso(row["updated_at"])}

    def full(self, row: dict) -> dict:
        snap = row["snapshots"][-1] if row["snapshots"] else None
        stale = row["refresh_mode"] == "on_open" and (
            snap is None or snap["created_at"] < now() - timedelta(minutes=row["stale_after_minutes"]))
        return self.summary(row) | {
            "access": row["access"], "refresh_prompt": row["refresh_prompt"], "layout": copy.deepcopy(row["layout"]),
            "revision": row["revision"], "stale_after_minutes": row["stale_after_minutes"], "stale": stale,
            "created_at": iso(row["created_at"]),
            "snapshot": None if snap is None else {"id": snap["id"], "created_at": iso(snap["created_at"]), "data": copy.deepcopy(snap["data"])}}

    def listing(self) -> list[dict]:
        rows = sorted(self.rows.values(), key=lambda r: (-r["updated_at"].timestamp(), r["id"]))
        return [self.summary(r) for r in rows]

    def advance(self, row: dict) -> None:
        """One status poll of a running refresh: the fourth ends it."""
        if row["refresh_status"] != "running":
            return
        row["polls"] += 1
        if row["polls"] <= POLLS_RUNNING:
            return
        t = now()
        first = row["refresh_prompt"].split(maxsplit=1)[0] if row["refresh_prompt"].strip() else ""
        code = None
        if first.startswith("fail:"):
            code = first[5:] if first[5:] in CODES else "run_failed"
        elif not self.resolve(row["agent_ref"], row["access"])[0] or self.problem(row["agent_ref"]):
            code = "agent_unavailable"
        if code:
            row.update(last_refresh_status="failed", last_refresh_error=code)
        else:
            row["refreshes"] += 1
            prev = row["snapshots"][-1]["data"] if row["snapshots"] else {}
            data = row["make"](row["refreshes"]) if row["make"] else nudged(prev, 1)
            row["snapshots"] = (row["snapshots"] + [{"id": str(uuid.uuid4()), "created_at": t, "data": data}])[-MAX_SNAPSHOTS:]
            row.update(last_refresh_status="ok", last_refresh_error=None, last_refreshed_at=t)
        row.update(refresh_status="idle", polls=0, updated_at=t)

    # ---- routes ----
    @staticmethod
    def no_content(h) -> None:
        h.send_response(204); h.send_header("Content-Length", "0"); h.end_headers()  # noqa: E702

    @staticmethod
    def read_body(h) -> tuple[object, list[dict] | None, bool]:
        """(body, shape errors, too large): a body over 64 KB is read and refused."""
        raw = h.body()
        if len(raw) > BODY_MAX:
            return None, None, True
        try:
            return json.loads(raw or b"null"), None, False
        except ValueError:
            return None, [_err(["body"], "JSON decode error", "json_invalid")], False

    def find(self, did: str) -> dict | None:
        return self.rows.get(did) if ID_RE.fullmatch(did) else None

    def handle(self, h, method: str, parts: list[str]) -> None:  # noqa: C901 - a router
        """`parts` start after /my/dashboards."""
        if not self.on:
            return h.detail(404, "Not Found")
        if not parts:
            if method != "GET":
                return h.detail(405, "Method Not Allowed")
            with self.lock:
                return h.send_json(200, self.listing())
        if parts == ["agents"]:
            if method != "GET":
                return h.detail(405, "Method Not Allowed")
            with self.lock:
                return h.send_json(200, self.pickable())
        if parts == ["from-file"]:
            if method != "POST":
                return h.detail(405, "Method Not Allowed")
            return self.from_file(h)
        did = parts[0]
        if len(parts) == 1:
            if method == "GET":
                with self.lock:
                    row = self.find(did)
                    if row is None:
                        return h.detail(404, NOT_FOUND)
                    return h.detail(422, UNREADABLE) if row.get("unreadable") else h.send_json(200, self.full(row))
            if method == "PATCH":
                return self.patch(h, did)
            if method == "DELETE":
                with self.lock:
                    if self.find(did) is None:
                        return h.detail(404, NOT_FOUND)
                    self.rows.pop(did)  # a running refresh is cancelled with it and records nothing
                return self.no_content(h)
            return h.detail(405, "Method Not Allowed")
        if parts[1:] == ["refresh"] and method == "POST":
            return self.refresh(h, did)
        if parts[1:] == ["status"] and method == "GET":
            with self.lock:
                row = self.find(did)
                if row is None:
                    return h.detail(404, NOT_FOUND)
                self.advance(row)
                snap = row["snapshots"][-1] if row["snapshots"] else None
                return h.send_json(200, {"refreshing": row["refresh_status"] == "running",
                                         "last_refreshed_at": iso(row["last_refreshed_at"]),
                                         "last_refresh_status": row["last_refresh_status"],
                                         "last_refresh_error": row["last_refresh_error"],
                                         "snapshot_id": snap["id"] if snap else None})
        return h.detail(404, "Not Found")

    def from_file(self, h) -> None:
        body, errs, big = self.read_body(h)
        if big:
            return h.detail(413, TOO_LARGE)
        errs = errs or shape_errors(body, FROM_FILE)
        if errs:
            return h.send_json(422, {"detail": errs})
        f = self.store.files.get(body["file_id"])
        if f is None or f.get("conversation_id") not in getattr(self.store, "conversations", {}):
            return h.detail(404, FILE_NOT_FOUND)
        spec = parse_v1(f["data"]) if f["media_type"] == DASHBOARD_TYPE else None
        if spec is None:
            return h.detail(422, NOT_A_DASHBOARD)
        if converted_columns(spec) > MAX_CONVERTED_COLUMNS:
            return h.detail(422, TOO_MANY_COLUMNS)
        fields, rule = field_rules({"title": spec["title"]} | body)
        if rule:
            return h.detail(422, rule)
        with self.lock:
            access, refusal = self.choose_agent(body["agent_ref"])
            if refusal:
                return h.detail(422, refusal)
            if len(self.rows) >= MAX_DASHBOARDS:
                return h.detail(422, TOO_MANY)
            layout, data = convert_v1(spec)
            layout["title"] = fields["title"]
            row = self.new_row(fields["title"], body["agent_ref"], access, fields["refresh_prompt"], layout, data,
                               mode=fields.get("refresh_mode", "manual"), stale=fields.get("stale_after_minutes", 60))
            return h.send_json(201, self.full(row))

    def patch(self, h, did: str) -> None:  # noqa: C901 - the contract's order
        body, errs, big = self.read_body(h)
        if big:
            return h.detail(413, TOO_LARGE)
        errs = errs or shape_errors(body, PATCH)
        expected = None
        if not errs:
            try:
                expected = datetime.fromisoformat(body["expected_updated_at"].replace("Z", "+00:00"))
            except ValueError:
                expected = None
            if expected is None or expected.tzinfo is None:
                errs = [_err(["body", "expected_updated_at"], "Input should have timezone info", "timezone_aware")]
        if errs:
            return h.send_json(422, {"detail": errs})
        with self.lock:
            row = self.find(did)
            if row is None:
                return h.detail(404, NOT_FOUND)
            if row.get("unreadable"):  # the real order: a layout this version cannot read is not edited (422 before 409)
                return h.detail(422, UNREADABLE)
            if expected != row["updated_at"]:
                return h.detail(409, CHANGED)
            if "widgets" in body:
                stored = [w["id"] for w in row["layout"]["widgets"]]
                sent = [w["id"] for w in body["widgets"]]
                if sorted(sent) != sorted(stored) or len(set(sent)) != len(sent):
                    return h.detail(422, WIDGETS_RULE)
            fields, rule = field_rules(body)
            if rule:
                return h.detail(422, rule)
            if "agent_ref" in body:
                access, refusal = self.choose_agent(body["agent_ref"])
                if refusal:
                    return h.detail(422, refusal)
                row.update(agent_ref=body["agent_ref"], access=access)
            if "widgets" in body:
                by_id = {w["id"]: w for w in row["layout"]["widgets"]}
                row["layout"]["widgets"] = [by_id[w["id"]] | {"hidden": w["hidden"]} for w in body["widgets"]]
            if "title" in fields:
                row["layout"]["title"] = fields["title"]
            if "description" in fields:
                row["layout"].pop("description", None)
                if fields["description"]:
                    row["layout"]["description"] = fields["description"]
            row.update(fields)
            row.update(revision=row["revision"] + 1, updated_at=max(now(), row["updated_at"] + timedelta(microseconds=1)))
            return h.send_json(200, self.full(row))

    def refresh(self, h, did: str) -> None:
        with self.lock:
            row = self.find(did)
            if row is None:
                return h.detail(404, NOT_FOUND)
            if row["access"] == "advanced" and not self.developer():
                return h.detail(403, ADVANCED)
            t = now()
            if sum(1 for r in self.rows.values() if self.running(r, t)) >= MAX_REFRESH_PER_USER:
                return h.detail(429, BUSY)
            if self.running(row, t):
                return h.detail(409, RUNNING)
            row.update(refresh_status="running", refresh_started_at=t, updated_at=t, polls=0)
            return h.send_json(202, {"refreshing": True})
