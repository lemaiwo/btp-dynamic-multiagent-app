"""HTTP routes of saved dashboards: ``/chat/api/my/dashboards`` (design
2026-12-27, local), the refresh of one and its status.

The router's own prefix is ``/my/dashboards``: it is included by
``my_routes.router`` (prefix ``/chat/api``, behind ``require_user``), like the
routines' and memory's. With ``CHAT_DASHBOARDS`` exactly ``0`` every route is
a 404 ``Not Found`` before the body is read (a router dependency).

**Owner isolation.** Every read and write takes the caller's principal
(``store.caller()``) and nothing of the body: another user's dashboard, a
deleted one and an id of another form are all ``404 No such dashboard``; a
file that is not the caller's chat file is ``404 No such file``.

**Bodies** are read raw (at most :data:`BODY_MAX` bytes, counted while they
arrive: 413) and validated by strict pydantic models (``extra="forbid"``); a
body of the wrong shape is the app's 422 without the input
(``agents/validation_errors.py``). Every other refusal is ``{"detail": <a
fixed text>}`` that names no value, in the order of the contract.

**The agent** of a dashboard must resolve at the caller's tier
(``user_agents.resolve_agent_ref``: else ``Unknown agent``) and pass the
refresh rule (``dashboard_rules.agent_problem``): a refresh runs unattended,
so it may only read. Its tier sets the dashboard's ``access``.

Titles and descriptions go through ``store.one_line`` without a cut, so the
server cleans exactly as the web chat's ``oneLine`` does, and an over-long
value is refused, never cut. Nothing of a title, prompt, layout or snapshot
is logged: a log line names the dashboard id and the exception class only.
"""

from __future__ import annotations

import json
import logging
import os
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from agents.access import ADVANCED, BASIC, agent_allowed, caller_is_developer, tier_of
from agents.db import ChatUserAgent, SessionLocal, stamp_moved
from agents.ide.models import iso_utc
from agents.json_schema_subset import SchemaError
from agents.loc_fields import UNKNOWN_FIELD
from agents.text_units import utf16_units
from agents.webchat import dashboard_layout as dl
from agents.webchat import dashboard_refresh as refresh
from agents.webchat import dashboard_store as ds
from agents.webchat import store
from agents.webchat import user_agents as ua
from agents.webchat.dashboard import DASHBOARD_MEDIA_TYPE, parse_dashboard
from agents.webchat.dashboard_models import ChatDashboardSnapshot
from agents.webchat.dashboard_rules import agent_problem

logger = logging.getLogger(__name__)

SWITCH_ENV = "CHAT_DASHBOARDS"
BODY_MAX = 64 * 1024
DEFAULT_STALE_MINUTES = 60

NOT_FOUND = "No such dashboard"
FILE_NOT_FOUND = "No such file"
TOO_LARGE = "The request body is larger than 64 KB"
NOT_A_DASHBOARD = "The file is not a dashboard"
# Not in the contract: a chat dashboard whose columns pass the data
# contract's caps (``check_contract``: 200 properties, 32,000 characters).
TOO_MANY_COLUMNS = "This dashboard has too many columns to be saved"
UNKNOWN_AGENT = "Unknown agent"
CANNOT_REFRESH = "This agent cannot refresh dashboards: "
CHANGED = "The dashboard was changed meanwhile: reload it"
WIDGETS_RULE = "widgets: must list every widget once"
TITLE_RULE = "title: must be 1 to 120 characters on one line"
DESCRIPTION_RULE = "description: must be at most 300 characters on one line"
PROMPT_LENGTH = "refresh_prompt: must be 1 to 4,000 characters"
PROMPT_CONTROL = ("refresh_prompt: control characters other than line feed and tab "
                  "are not allowed")
STALE_RULE = "stale_after_minutes: must be a whole number from 5 to 10,080"
UNREADABLE = "This dashboard cannot be shown in this version."
ADVANCED_ONLY = "Advanced access needs the developer role"


def dashboards_enabled() -> bool:
    """Whether dashboards are on: off only for ``CHAT_DASHBOARDS`` exactly
    ``0``. Read at every call, like ``CHAT_MEMORY``."""
    return os.environ.get(SWITCH_ENV) != "0"


async def _switched_on() -> None:
    if not dashboards_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/my/dashboards", tags=["webchat"],
                   dependencies=[Depends(_switched_on)])


# ---------------------------------------------------------------------------
# Bodies
# ---------------------------------------------------------------------------
_Ref = Annotated[str, Field(max_length=ds.AGENT_REF_MAX)]
Mode = Literal["manual", "on_open"]


class FromFileIn(BaseModel):
    """``title`` absent: the chat dashboard's own. An explicit ``null`` is a
    shape error (the defaults below are not validated, a sent value is)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    file_id: Annotated[str, Field(max_length=36)]
    title: str = None  # type: ignore[assignment]
    agent_ref: _Ref
    refresh_prompt: str
    refresh_mode: Mode = "manual"
    stale_after_minutes: int = DEFAULT_STALE_MINUTES


class WidgetIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Annotated[str, Field(max_length=64)]
    hidden: bool


class PatchIn(BaseModel):
    """What was sent is ``model_fields_set``; only ``description`` may be
    ``null`` (it clears the description)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_updated_at: AwareDatetime
    title: str = None  # type: ignore[assignment]
    description: str | None = None
    widgets: list[WidgetIn] = None  # type: ignore[assignment]
    refresh_prompt: str = None  # type: ignore[assignment]
    refresh_mode: Mode = None  # type: ignore[assignment]
    stale_after_minutes: int = None  # type: ignore[assignment]
    agent_ref: _Ref = None  # type: ignore[assignment]


Body = TypeVar("Body", bound=BaseModel)


async def _read(request: Request, model: type[Body]) -> Body:
    """The body as ``model``: 413 past :data:`BODY_MAX` bytes (declared or
    counted while read), the app's 422 for JSON of the wrong shape."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > BODY_MAX:
        raise HTTPException(status_code=413, detail=TOO_LARGE)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > BODY_MAX:
            raise HTTPException(status_code=413, detail=TOO_LARGE)
    try:
        return model.model_validate_json(bytes(raw))
    except ValidationError as exc:
        raise RequestValidationError([
            {"loc": ("body", *(_loc_part(p) for p in err["loc"])), "msg": err["msg"],
             "type": err["type"]}
            for err in exc.errors(include_url=False, include_context=False,
                                  include_input=False)
        ]) from None


# Every field name a body may hold: any other key in a ``loc`` is the
# client's own text (an unknown key) and is never repeated.
_KNOWN_FIELDS = frozenset(FromFileIn.model_fields) | frozenset(PatchIn.model_fields) \
    | frozenset(WidgetIn.model_fields)


def _loc_part(part: Any) -> Any:
    if isinstance(part, int) and not isinstance(part, bool):
        return part
    return part if part in _KNOWN_FIELDS else UNKNOWN_FIELD


# ---------------------------------------------------------------------------
# Field rules (422, fixed texts)
# ---------------------------------------------------------------------------
def _refuse(detail: str, status: int = 422) -> HTTPException:
    return HTTPException(status_code=status, detail=detail)


def _clean(value: str) -> str:
    """``store.one_line`` without its cut: the web chat cleans the same way."""
    return store.one_line(value, len(value))


def checked_title(value: str) -> str:
    title = _clean(value)
    if not title or utf16_units(title) > ds.TITLE_MAX:
        raise _refuse(TITLE_RULE)
    return title


def checked_description(value: str | None) -> str | None:
    description = _clean(value) if value is not None else ""
    if utf16_units(description) > ds.DESCRIPTION_MAX:
        raise _refuse(DESCRIPTION_RULE)
    return description or None


def checked_prompt(value: str) -> str:
    """CR / CRLF made line feeds; 1..4,000 code points, not blank; no control
    character but line feed and tab, no lone surrogate."""
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or len(text) > ds.REFRESH_PROMPT_MAX:
        raise _refuse(PROMPT_LENGTH)
    if any(ch not in "\n\t" and unicodedata.category(ch) in ("Cc", "Cs") for ch in text):
        raise _refuse(PROMPT_CONTROL)
    return text


def checked_stale(value: int) -> int:
    if not ds.STALE_MIN <= value <= ds.STALE_MAX:
        raise _refuse(STALE_RULE)
    return value


async def choose_agent(principal: str, ref: str | None) -> str:
    """The access of a dashboard on ``ref``: 422 ``Unknown agent`` when the
    caller may not use it at their tier, 422 ``This agent cannot refresh
    dashboards: <rule>`` when it may not refresh one (the orchestrator, for
    ``ref`` None, included); else ``advanced`` for an agent of that tier."""
    tier = ADVANCED if caller_is_developer() else BASIC
    target = await ua.resolve_agent_ref(principal, ref, tier)
    if isinstance(target, str):
        raise _refuse(UNKNOWN_AGENT)
    async with SessionLocal() as db:
        problem = await agent_problem(db, target)
        usable = await ua.chat_agents(db) if target.kind == "mine" else {}
    if problem is not None:
        raise _refuse(CANNOT_REFRESH + problem)
    if target.kind == "admin" and target.admin_row is not None:
        own = tier_of(target.admin_row)
    elif target.kind == "mine" and target.user_row is not None:
        own = ua.personal_tier(target.user_row, usable)
    else:
        own = ADVANCED  # unreachable after agent_problem; fails closed
    return BASIC if own == BASIC else ADVANCED


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------
def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return iso_utc(_utc(value))


def _refreshing(row: Any) -> bool:
    """A refresh holds the lock: ``running`` with a start stamp younger than
    ``STALE_LOCK_SECONDS``. An older lock is a dead run that a new refresh
    may take over, so it is not shown as refreshing (else a page would poll
    for ever)."""
    started = _utc(row.refresh_started_at)
    return (row.refresh_status == ds.RUNNING and started is not None
            and started > datetime.now(timezone.utc)
            - timedelta(seconds=ds.STALE_LOCK_SECONDS))


class _Agents:
    """The ``agent`` block of one request's answers, each ref and access
    looked up once (a listing has at most 50 dashboards)."""

    def __init__(self, principal: str) -> None:
        self.principal = principal
        self._seen: dict[tuple[str, str], dict[str, Any]] = {}

    async def block(self, ref: str, access: str) -> dict[str, Any]:
        key = (ref, access)
        if key not in self._seen:
            self._seen[key] = {"ref": ref, **await self._look(ref, access)}
        return self._seen[key]

    async def _look(self, ref: str, access: str) -> dict[str, Any]:
        try:
            kind, value = ua.parse_ref(ref)
        except ValueError:
            return {"name": None, "usable": False}
        target = await ua.resolve_agent_ref(self.principal, ref, access)
        async with SessionLocal() as db:
            if kind == "admin":
                name = value
            else:  # the personal agent's name, also when not usable at ``access``
                name = (await db.execute(
                    select(ChatUserAgent.name).where(ChatUserAgent.id == value,
                                                     ChatUserAgent.principal == self.principal)
                )).scalar_one_or_none()
            usable = (not isinstance(target, str)
                      and await agent_problem(db, target) is None)
        return {"name": name, "usable": usable}


async def _summary(row: Any, agents: _Agents) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": row.title,
        "description": row.description,
        "agent": await agents.block(row.agent_ref, row.access),
        "refresh_mode": row.refresh_mode,
        "refreshing": _refreshing(row),
        "last_refreshed_at": _iso(row.last_refreshed_at),
        "last_refresh_status": row.last_refresh_status,
        "last_refresh_error": row.last_refresh_error,
        "updated_at": _iso(row.updated_at),
    }


def _layout(row: Any) -> dict[str, Any]:
    """The stored layout for the page; 422 :data:`UNREADABLE` when its shell
    is broken or of a later version (``read_layout`` refuses it), never a
    500. The list does not read layouts, and a delete still works."""
    try:
        return dl.read_layout(row.layout_json)
    except (ValueError, RecursionError) as exc:
        logger.warning("dashboards: the stored layout of %s could not be read (%s)",
                       row.id, type(exc).__name__)
        raise _refuse(UNREADABLE) from None


async def _dashboard(db: Any, principal: str, row: Any, agents: _Agents) -> dict[str, Any]:
    snap = await ds.newest_snapshot(db, principal, row.id)
    snapshot = None
    if snap is not None:
        try:
            snapshot = {"id": snap.id, "created_at": _iso(snap.created_at),
                        "data": json.loads(snap.data_json)}
        except (ValueError, RecursionError) as exc:
            logger.warning("dashboards: a snapshot of %s could not be read (%s)",
                           row.id, type(exc).__name__)
    newest = _utc(snap.created_at) if snapshot is not None else None
    stale = row.refresh_mode == "on_open" and (
        newest is None or newest < datetime.now(timezone.utc)
        - timedelta(minutes=row.stale_after_minutes))
    return {
        **await _summary(row, agents),
        "access": row.access,
        "refresh_prompt": row.refresh_prompt,
        "layout": _layout(row),
        "revision": row.revision,
        "stale_after_minutes": row.stale_after_minutes,
        "stale": stale,
        "created_at": _iso(row.created_at),
        "snapshot": snapshot,
    }


def _compact(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _shell(layout: dict[str, Any], title: str, description: str | None) -> None:
    """The layout's own title and description follow the dashboard's."""
    layout["title"] = title
    layout.pop("description", None)
    if description is not None:
        layout["description"] = description


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@router.get("")
async def list_dashboards() -> list[dict[str, Any]]:
    principal = store.caller()
    agents = _Agents(principal)
    async with SessionLocal() as db:
        rows = await ds.list_for(db, principal)
    return [await _summary(row, agents) for row in rows]


@router.get("/agents")
async def pickable_agents() -> list[dict[str, Any]]:
    """The agents the caller may pick: usable at their tier and allowed to
    refresh; admin agents by name, then the caller's own by name."""
    principal = store.caller()
    tier = ADVANCED if caller_is_developer() else BASIC
    admin: list[dict[str, Any]] = []
    mine: list[dict[str, Any]] = []
    async with SessionLocal() as db:
        usable = await ua.chat_agents(db)
        for row in sorted(usable.values(), key=lambda r: (r.name.casefold(), r.name)):
            ref = ua.ADMIN_PREFIX + row.name
            if (len(ref) > ds.AGENT_REF_MAX or not agent_allowed(row, tier)
                    or await agent_problem(db, ua.RefTarget("admin", row.name,
                                                            admin_row=row)) is not None):
                continue
            admin.append({"ref": ref, "name": row.name, "kind": "admin",
                          "tier": BASIC if tier_of(row) == BASIC else ADVANCED})
        own = (await db.execute(
            select(ChatUserAgent).where(ChatUserAgent.principal == principal))).scalars().all()
        for row in sorted(own, key=lambda r: (r.name.casefold(), r.name)):
            own_tier = ua.personal_tier(row, usable)
            if (not agent_allowed(own_tier, tier)
                    or await agent_problem(db, ua.RefTarget("mine", row.name,
                                                            user_row=row)) is not None):
                continue
            mine.append({"ref": ua.MINE_PREFIX + row.id, "name": row.name, "kind": "mine",
                         "tier": own_tier})
    return admin + mine


@router.post("/from-file", status_code=201)
async def save_from_file(request: Request) -> dict[str, Any]:
    """Save a dashboard the chat made: its data becomes snapshot 0."""
    body = await _read(request, FromFileIn)
    principal = store.caller()
    async with SessionLocal() as db:
        found = await store.get_file(db, body.file_id, principal)
        if found is None:
            raise _refuse(FILE_NOT_FOUND, 404)
        media_type, data, conversation_id = found.media_type, bytes(found.data), \
            found.conversation_id
    if media_type != DASHBOARD_MEDIA_TYPE:
        raise _refuse(NOT_A_DASHBOARD)
    try:
        layout, contract, first = dl.convert_v1(parse_dashboard(data))
    except SchemaError:
        raise _refuse(TOO_MANY_COLUMNS) from None
    except (ValueError, RecursionError):
        raise _refuse(NOT_A_DASHBOARD) from None
    raw = dl.layout_dict(layout)
    title = checked_title(body.title if "title" in body.model_fields_set else raw["title"])
    description = checked_description(raw.get("description"))
    prompt = checked_prompt(body.refresh_prompt)
    stale = checked_stale(body.stale_after_minutes)
    access = await choose_agent(principal, body.agent_ref)
    _shell(raw, title, description)
    async with SessionLocal() as db:
        try:
            row = await ds.create(
                db, principal, title=title, description=description,
                agent_ref=body.agent_ref, access=access, refresh_prompt=prompt,
                contract=contract, layout=_compact(raw), refresh_mode=body.refresh_mode,
                stale_after_minutes=stale, source_conversation_id=conversation_id,
                first_data=first)
        except ds.DashboardRefused as exc:
            raise _refuse(exc.detail) from None
        return await _dashboard(db, principal, row, _Agents(principal))


@router.get("/{did}")
async def get_dashboard(did: str) -> dict[str, Any]:
    principal = store.caller()
    async with SessionLocal() as db:
        row = await ds.get_owned(db, principal, did)
        if row is None:
            raise _refuse(NOT_FOUND, 404)
        return await _dashboard(db, principal, row, _Agents(principal))


def _stored_layout(row: Any) -> dict[str, Any]:
    """The stored layout as it is stored, for an edit: 422 :data:`UNREADABLE`
    (nothing written) when this version cannot read it, so an edit never
    replaces it with an empty one."""
    _layout(row)
    return json.loads(row.layout_json)


def _reordered(stored: dict[str, Any], widgets: list[WidgetIn]) -> dict[str, Any]:
    """``stored`` (a readable layout) with its widgets in the order sent and
    ``hidden`` as sent; 422 unless ``widgets`` names every stored widget
    exactly once (the ids the page was given, ``read_layout``'s, which keep
    the stored order)."""
    ids = [w["id"] for w in dl.read_layout(stored)["widgets"]]
    sent = [w.id for w in widgets]
    if len(sent) != len(ids) or set(sent) != set(ids):
        raise _refuse(WIDGETS_RULE)
    place = {wid: index for index, wid in enumerate(ids)}
    items = stored["widgets"]
    stored["widgets"] = [
        {**items[place[w.id]], "hidden": w.hidden} if isinstance(items[place[w.id]], dict)
        else items[place[w.id]]
        for w in widgets]
    return stored


@router.patch("/{did}")
async def patch_dashboard(did: str, request: Request) -> dict[str, Any]:
    body = await _read(request, PatchIn)
    sent = body.model_fields_set
    principal = store.caller()
    async with SessionLocal() as db:
        row = await ds.get_owned(db, principal, did)
    if row is None:
        raise _refuse(NOT_FOUND, 404)
    stored = _stored_layout(row)  # one this version cannot read is not edited: 422
    if stamp_moved(row.updated_at, body.expected_updated_at):
        raise _refuse(CHANGED, 409)
    layout = _reordered(stored, body.widgets) if "widgets" in sent else None
    changes: dict[str, Any] = {}
    if "title" in sent:
        changes["title"] = checked_title(body.title)
    if "description" in sent:
        changes["description"] = checked_description(body.description)
    if "refresh_prompt" in sent:
        changes["refresh_prompt"] = checked_prompt(body.refresh_prompt)
    if "stale_after_minutes" in sent:
        changes["stale_after_minutes"] = checked_stale(body.stale_after_minutes)
    if "refresh_mode" in sent:
        changes["refresh_mode"] = body.refresh_mode
    if "agent_ref" in sent:
        changes["access"] = await choose_agent(principal, body.agent_ref)
        changes["agent_ref"] = body.agent_ref
    if layout is not None or "title" in changes or "description" in changes:
        if layout is None:
            layout = stored
        _shell(layout, changes.get("title", row.title),
               changes["description"] if "description" in changes else row.description)
        changes["layout"] = _compact(layout)
    async with SessionLocal() as db:
        try:
            result = await ds.patch(db, principal, did, body.expected_updated_at, changes)
        except ds.DashboardRefused as exc:
            raise _refuse(exc.detail) from None
        if result is None:  # deleted meanwhile
            raise _refuse(NOT_FOUND, 404)
        if result == "stale":
            raise _refuse(CHANGED, 409)
        return await _dashboard(db, principal, result, _Agents(principal))


@router.delete("/{did}", status_code=204)
async def delete_dashboard(did: str) -> Response:
    """Delete the dashboard with its snapshots. A running refresh of it is
    cancelled first (only once the dashboard is known to be the caller's);
    whatever it records on its way out, the delete removes, and a finish that
    comes later finds no row and writes nothing."""
    principal = store.caller()
    async with SessionLocal() as db:
        row = await ds.get_owned(db, principal, did)
    if row is None:
        raise _refuse(NOT_FOUND, 404)
    await refresh.cancel(row.id)
    async with SessionLocal() as db:
        if not await ds.delete(db, principal, did):
            raise _refuse(NOT_FOUND, 404)
    # A refresh POSTed between the cancel and the delete would otherwise run
    # (up to the deadline) for a dashboard that is gone; it writes nothing.
    await refresh.cancel(row.id)
    return Response(status_code=204)


@router.post("/{did}/refresh", status_code=202)
async def refresh_dashboard(did: str) -> dict[str, Any]:
    """Start a refresh; it runs in a task that holds a copy of this
    request's context, so its tools act as the caller. Refusals in this
    order: 404, 422 (a layout this version cannot show: a run would make
    data nobody can see), 403 (an advanced dashboard needs the developer
    role, judged now), 429 (slots), 409 (the lock)."""
    principal = store.caller()
    async with SessionLocal() as db:
        row = await ds.get_owned(db, principal, did)
    if row is None:
        raise _refuse(NOT_FOUND, 404)
    _layout(row)
    if row.access != BASIC and not caller_is_developer():
        raise _refuse(ADVANCED_ONLY, 403)
    try:
        await refresh.start(row.id, principal)
    except refresh.RefreshRefused as exc:
        raise _refuse(exc.detail, exc.status) from None
    return {"refreshing": True}


@router.get("/{did}/status")
async def dashboard_status(did: str) -> dict[str, Any]:
    """What a page polls while a refresh runs; reads no layout and no data
    (the newest snapshot's id only)."""
    principal = store.caller()
    async with SessionLocal() as db:
        row = await ds.get_owned(db, principal, did)
        if row is None:
            raise _refuse(NOT_FOUND, 404)
        snapshot_id = (await db.execute(
            select(ChatDashboardSnapshot.id)
            .where(ChatDashboardSnapshot.dashboard_id == row.id)
            .order_by(ChatDashboardSnapshot.created_at.desc(),
                      ChatDashboardSnapshot.id.desc())
            .limit(1))).scalar_one_or_none()
    return {
        "refreshing": _refreshing(row),
        "last_refreshed_at": _iso(row.last_refreshed_at),
        "last_refresh_status": row.last_refresh_status,
        "last_refresh_error": row.last_refresh_error,
        "snapshot_id": snapshot_id,
    }
