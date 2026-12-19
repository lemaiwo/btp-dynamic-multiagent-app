"""HTTP routes of web chat routines: ``/chat/api/my/routines``.

The router's own prefix is ``/my/routines``: it is included by
``my_routes.router`` (prefix ``/chat/api``, behind ``require_user``), so the
app reaches it wherever the personal-agent routes are included.

Every route is owner-scoped by the caller's principal (``store.caller``):
another user's routine is a 404. With ``CHAT_ROUTINES=0`` every route is a
404 before the body is read (a router dependency). A refused body is the
app's 422 without the input (``agents/validation_errors.py``); every other
refusal is ``{"detail": "<fixed text>"}`` that names no value.

The agent a routine names is checked AS BASIC, whatever roles the caller
holds: a routine runs with basic access and no user token (the design's
identity rule), so an agent that needs advanced access is refused here
(:data:`NEEDS_BASIC`) rather than failing at every run. The check runs when
``agent_ref`` changes or the routine is (or stays) on; a routine that is
switched off can always be saved, so a user can switch off a routine whose
agent went away.

``POST /{id}/run`` claims the routine (``routine_store.claim_now``: 409 while
it runs) and hands it to ``routine_runner.spawn``, the very path of a
scheduled run; the scheduler loop is ``agents/webchat/routine_runner.py``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from agents.access import ADVANCED, BASIC
from agents.db import SessionLocal
from agents.webchat import routine_runner, store
from agents.webchat import routine_store as rs
from agents.webchat import user_agents as ua
from agents.webchat.routines import MAX_ROUTINES, RoutineIn, routines_enabled

NOT_FOUND = "No such routine"
NAME_EXISTS = "a routine of this name exists"
LIMIT = f"You can have at most {MAX_ROUTINES} routines"
UNKNOWN_AGENT = "Unknown agent"
NEEDS_BASIC = ("Routines run with basic access: pick an agent that does not need "
               "advanced access")
IS_RUNNING = "The routine is running"


async def _switched_on() -> None:
    if not routines_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/my/routines", tags=["webchat"],
                   dependencies=[Depends(_switched_on)])


async def _checked_agent_ref(principal: str, ref: str | None) -> None:
    """422 unless the caller may use ``ref`` in a basic conversation; the
    text says when only advanced access would allow it."""
    if not isinstance(await ua.resolve_agent_ref(principal, ref, BASIC), str):
        return
    wider = await ua.resolve_agent_ref(principal, ref, ADVANCED)
    detail = UNKNOWN_AGENT if isinstance(wider, str) else NEEDS_BASIC
    raise HTTPException(status_code=422, detail=detail)


async def _answer(db: AsyncSession, principal: str, rows: list[Any]) -> list[dict[str, Any]]:
    names = await ua.display_names(db, principal, [row.agent_ref for row in rows])
    return [rs.routine_out(row, names.get(row.agent_ref)) for row in rows]


def _store_refusal(exc: ValueError) -> HTTPException | None:
    """The answer to a refusal code of the store; ``None`` for anything else."""
    if str(exc) == rs.LIMIT_REACHED:
        return HTTPException(status_code=422, detail=LIMIT)
    if str(exc) == rs.NAME_TAKEN:
        return HTTPException(status_code=409, detail=NAME_EXISTS)
    return None


@router.get("")
async def list_routines() -> list[dict[str, Any]]:
    principal = store.caller()
    async with SessionLocal() as db:
        return await _answer(db, principal, await rs.list_routines(db, principal))


@router.post("", status_code=201)
async def create_routine(body: RoutineIn) -> dict[str, Any]:
    principal = store.caller()
    await _checked_agent_ref(principal, body.agent_ref)
    async with SessionLocal() as db:
        try:
            row = await rs.create_routine(db, principal, body)
        except ValueError as exc:
            refusal = _store_refusal(exc)
            if refusal is None:
                raise
            raise refusal from None
        return (await _answer(db, principal, [row]))[0]


@router.put("/{rid}")
async def replace_routine(rid: str, body: RoutineIn) -> dict[str, Any]:
    principal = store.caller()
    async with SessionLocal() as db:
        current = await rs.get_routine(db, principal, rid)
        if current is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        ref_changed = current.agent_ref != body.agent_ref
    if body.enabled or ref_changed:
        await _checked_agent_ref(principal, body.agent_ref)
    async with SessionLocal() as db:
        try:
            row = await rs.update_routine(db, principal, rid, body)
        except ValueError as exc:
            refusal = _store_refusal(exc)
            if refusal is None:
                raise
            raise refusal from None
        if row is None:  # deleted meanwhile
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        return (await _answer(db, principal, [row]))[0]


@router.delete("/{rid}", status_code=204)
async def delete_routine(rid: str) -> Response:
    async with SessionLocal() as db:
        if not await rs.delete_routine(db, store.caller(), rid):
            raise HTTPException(status_code=404, detail=NOT_FOUND)
    return Response(status_code=204)


@router.post("/{rid}/run", status_code=202)
async def run_routine(rid: str) -> dict[str, bool]:
    """Run the routine now, exactly as the schedule would: as its owner,
    without the caller's token or claims, at basic access
    (``routine_runner.spawn``). Does not move the schedule; 409 while the
    routine runs (a Run now or a scheduled run), also while its run waits
    for a slot in this process (``routine_runner.holds``)."""
    principal = store.caller()
    async with SessionLocal() as db:
        if await rs.get_routine(db, principal, rid) is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        if routine_runner.holds(rid):
            raise HTTPException(status_code=409, detail=IS_RUNNING)
        if not await rs.claim_now(db, principal, rid, rs.utcnow()):
            raise HTTPException(status_code=409, detail=IS_RUNNING)
    routine_runner.spawn(rid)
    return {"started": True}
