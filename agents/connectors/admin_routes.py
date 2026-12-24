"""``/admin/api/connectors``: the connector catalogue for the admin.

Every route has its own ``require_admin``; bodies are read raw (at most
64 KB, 413 beyond) and checked by the store (`agents.connectors.store`, the
one reading), so a refusal is a 422 ``<field>: <rule>`` with a fixed text and
never repeats a value. The secret is never answered: ``has_secret`` says
whether one is stored.

* ``GET /types``: the types and their fields (`types.TYPES`).
* ``GET ""``: every entry with ``users_enabled`` and ``problems`` (fixed texts).
* ``POST ""``: 201 Detail; 409 ``a connector of this slug exists``.
* ``GET /{id}``: Detail = the entry plus ``redirect_uri`` (what the admin
  registers at Microsoft or Google).
* ``PUT /{id}``: ``expected_updated_at`` required (409 ``The connector was
  changed meanwhile: reload it`` when absent or moved); ``slug`` / ``type`` 409
  ``The slug and type of a connector cannot change``; ``secret`` absent keeps,
  an object replaces.
* ``DELETE /{id}``: 204.

A write of an ``agent_tools`` entry moves the ``share_tools`` mirror the
registry build reads, so it rebuilds the running agents once after the
commit (``reloaded`` / ``reload_failed``; the 204 of a delete carries them as
``X-OData-Reloaded`` / ``X-OData-Reload-Failed``, as every admin delete does).
Every other type is read per turn and reloads nothing.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select

from agents.auth import current_base_url, current_principal, public_base_url, require_admin
from agents.connectors import config as cc
from agents.connectors import store as cs
from agents.connectors.types import TYPES, get_type
from agents.db import ChatUserConnector, SessionLocal, StaleRow, list_agents
from agents.odata.admin_routes import _bounded_body

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/connectors", tags=["connectors"])

BODY_BYTES = 64 * 1024
BODY_NOT_OBJECT = "body: must be an object"
CALLBACK_PATH = "/oauth/callback"

# The problems an entry can show in the list, fixed texts.
PROBLEM_CONFIG = "the stored configuration no longer passes the checks"
PROBLEM_SECRET = "no client secret is stored"
PROBLEM_AGENT_GONE = "the agent it offers no longer exists"
PROBLEM_AGENT_OFF = "the agent it offers is disabled"
PROBLEM_AGENT_TIER = "the agent it offers is of tier advanced; set the audience to advanced"

_NOT_RELOADED = {"reloaded": False, "reload_failed": False}


async def _body(request: Request) -> dict[str, Any]:
    raw = await _bounded_body(request, BODY_BYTES)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=422, detail=BODY_NOT_OBJECT) from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail=BODY_NOT_OBJECT)
    return data


def _principal() -> str | None:
    return current_principal.get(None)


def redirect_uri() -> str:
    """``<public base>/oauth/callback``: the approuter's route when it is
    configured, else the base this request was served under."""
    base = public_base_url() or (current_base_url.get(None) or "").rstrip("/")
    return f"{base}{CALLBACK_PATH}"


def problems_of(row: Any, agents: dict[str, Any]) -> list[str]:
    """Why an entry does not (or would not) work as stored: fixed texts."""
    problems: list[str] = []
    try:
        kind = get_type(row.type)
        config = kind.check_config(cs.config_of(row))
    except cc.ConnectorConfigError:
        return [PROBLEM_CONFIG]
    if kind.needs_secret(config) and not row.has_secret:
        problems.append(PROBLEM_SECRET)
    if row.type == "agent_tools":
        agent = agents.get(config["agent"])
        if agent is None:
            problems.append(PROBLEM_AGENT_GONE)
        else:
            if not agent.enabled:
                problems.append(PROBLEM_AGENT_OFF)
            problem = cc.agent_tools_problem(agent.mcp_servers)
            if problem:
                problems.append(problem)
            if (agent.tier or "basic") == "advanced" and row.audience == "everyone":
                problems.append(PROBLEM_AGENT_TIER)
    return problems


async def _users_enabled(session: Any) -> dict[str, int]:
    result = await session.execute(
        select(ChatUserConnector.connector_id, func.count())
        .group_by(ChatUserConnector.connector_id))
    return {connector_id: int(n) for connector_id, n in result.all()}


async def _summary(session: Any, row: Any) -> dict[str, Any]:
    agents = {a.name: a for a in await list_agents(session)}
    return {**cs.to_dict(row), "users_enabled": await cs.users_enabled_count(session, row.id),
            "problems": problems_of(row, agents)}


async def _detail(session: Any, row: Any) -> dict[str, Any]:
    return {**await _summary(session, row), "redirect_uri": redirect_uri()}


def _refused(exc: Exception) -> HTTPException:
    if isinstance(exc, cs.ConnectorConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, StaleRow):
        return HTTPException(status_code=409, detail=cs.STALE_TEXT)
    return HTTPException(status_code=422, detail=str(exc))


async def _reload_if_offering(*types: str | None) -> dict[str, bool]:
    if "agent_tools" not in types:
        return dict(_NOT_RELOADED)
    from agents.odata.admin_routes import reload_running_agents

    return await reload_running_agents("connector of type agent_tools saved")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@router.get("/types", dependencies=[Depends(require_admin)])
async def api_connector_types() -> list[dict[str, Any]]:
    return [kind.describe() for kind in TYPES.values()]


@router.get("", dependencies=[Depends(require_admin)])
async def api_list_connectors() -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        rows = await cs.list_connectors(session)
        agents = {a.name: a for a in await list_agents(session)}
        counts = await _users_enabled(session)
        return [{
            "id": row.id, "slug": row.slug, "type": row.type, "name": row.name,
            "description": row.description, "enabled": bool(row.enabled),
            "audience": row.audience, "users_enabled": counts.get(row.id, 0),
            "updated_at": cs.to_dict(row)["updated_at"], "problems": problems_of(row, agents),
        } for row in rows]


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_admin)])
async def api_create_connector(request: Request) -> dict[str, Any]:
    data = await _body(request)
    async with SessionLocal() as session:
        try:
            row = await cs.create_connector(session, data, principal=_principal())
        except (cc.ConnectorConfigError, cs.ConnectorConflict) as exc:
            raise _refused(exc) from None
        except cs.ConnectorStoreError:
            raise HTTPException(status_code=503, detail=cs.SECRET_NOT_STORED) from None
        answer = await _detail(session, row)
    logger.info("connector %s (%s) created by %s", row.slug, row.type, _principal())
    answer.update(await _reload_if_offering(row.type))
    return answer


@router.get("/{connector_id}", dependencies=[Depends(require_admin)])
async def api_get_connector(connector_id: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await cs.get_connector(session, connector_id)
        if row is None:
            raise HTTPException(status_code=404, detail=cs.NOT_FOUND)
        return await _detail(session, row)


@router.put("/{connector_id}", dependencies=[Depends(require_admin)])
async def api_update_connector(connector_id: str, request: Request) -> dict[str, Any]:
    data = await _body(request)
    if "slug" in data or "type" in data:
        raise HTTPException(status_code=409, detail=cs.FIXED_FIELDS)
    expected = data.pop("expected_updated_at", None)
    if expected is None:
        raise HTTPException(status_code=409, detail=cs.STALE_TEXT)
    async with SessionLocal() as session:
        try:
            row = await cs.update_connector(session, connector_id, data, principal=_principal(),
                                            expected_updated_at=expected)
        except (cc.ConnectorConfigError, cs.ConnectorConflict, StaleRow) as exc:
            raise _refused(exc) from None
        except cs.ConnectorStoreError:
            raise HTTPException(status_code=503, detail=cs.SECRET_NOT_STORED) from None
        if row is None:
            raise HTTPException(status_code=404, detail=cs.NOT_FOUND)
        answer = await _detail(session, row)
    logger.info("connector %s (%s) changed by %s", row.slug, row.type, _principal())
    answer.update(await _reload_if_offering(row.type))
    return answer


@router.delete("/{connector_id}", status_code=status.HTTP_204_NO_CONTENT,
               dependencies=[Depends(require_admin)])
async def api_delete_connector(connector_id: str, response: Response) -> None:
    async with SessionLocal() as session:
        row = await cs.get_connector(session, connector_id)
        if row is None:
            raise HTTPException(status_code=404, detail=cs.NOT_FOUND)
        slug, type_ = row.slug, row.type
        await cs.delete_connector(session, connector_id)
    logger.info("connector %s (%s) deleted by %s", slug, type_, _principal())
    outcome = await _reload_if_offering(type_)
    response.headers["X-OData-Reloaded"] = str(outcome["reloaded"]).lower()
    response.headers["X-OData-Reload-Failed"] = str(outcome["reload_failed"]).lower()


__all__ = ["PROBLEM_AGENT_GONE", "PROBLEM_AGENT_OFF", "PROBLEM_AGENT_TIER", "PROBLEM_CONFIG",
           "PROBLEM_SECRET", "problems_of", "redirect_uri", "router"]
