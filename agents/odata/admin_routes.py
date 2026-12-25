"""Admin API of the OData catalogue: ``/admin/api/odata/...``.

``agents/admin.py`` includes this router under its ``/admin`` prefix. Every
route carries ``require_admin`` itself rather than inheriting it from the
include: a route added here later is then visibly unprotected in review and
caught by ``tests/test_odata_admin_api.py``, instead of depending on how the
router happens to be mounted.

Request bodies are read as raw JSON and validated here, not declared as
pydantic parameters. FastAPI's own 422 echoes each refused ``input``, and a
catalogue field (a path, a destination name) is exactly where a URL with a
credential in it gets pasted by mistake. ``validate_odata_service`` names the
field and the rule, never the value; the same holds for every refusal below.

The same holds for what a remote system said: the ``$metadata`` preview
route answers with fixed texts or SAP's own short code and message
(``agents.odata.preview``), never a host, a URL or a page. The test-call
route (``agents.odata.testcall``) answers the same way, and never with a row.

This module imports ``agents.auth``, ``agents.db`` and the ``agents.odata``
modules only, never ``agents.admin`` (which imports it at the end of the
module).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import (
    BaseModel,
    ConfigDict,
    StrictBool,
    StrictStr,
    StringConstraints,
    ValidationError,
    field_validator,
)
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from agents.auth import current_principal, require_admin
from agents.db import (
    ODATA_AUDIT_OUTCOMES,
    ODataAuditLog,
    ODataService,
    SessionLocal,
    begin_exclusive_write,
    create_odata_service,
    delete_odata_service,
    get_odata_service,
    list_odata_audit,
    list_odata_services,
    odata_service_referrers,
    stamp_moved,
    update_odata_service,
    validate_odata_service,
)
from agents.loc_fields import loc_path, refusal_text
from agents.odata import destinations, preview, testcall
from agents.odata.models import (
    DESTINATION_NAME_RE,
    EDM_NAME_RE,
    MAX_DEFINITION_BYTES,
    SERVICE_NAME_RE,
)
from agents.odata.urls import confine_service_path

logger = logging.getLogger(__name__)

_Body = TypeVar("_Body", bound=BaseModel)

router = APIRouter(prefix="/api/odata", tags=["odata"])

_NOT_FOUND = "Service not found"
_TITLE_MAX = 120  # ODataServicePayload.title
_COPY_SUFFIX = " (copy)"
# The largest definition the gate accepts plus room for the other fields.
# Checked before anything is parsed: without it an admin token could make the
# worker buffer and parse a body of any size.
MAX_BODY_BYTES = MAX_DEFINITION_BYTES + 64 * 1024
_TOO_LARGE = "Request body too large"
# The preview request is five short fields.
METADATA_BODY_BYTES = 16 * 1024
# The test request is at most one entity set name.
TEST_BODY_BYTES = 4 * 1024
# The id column of the audit table is a 32-bit integer on Postgres; a larger
# bound parameter is a driver error there, i.e. a 500.
AUDIT_MAX_ID = 2_147_483_647
# The stable code of a refused preview, next to the text in `detail`.
ERROR_HEADER = "X-OData-Error"
# Optimistic concurrency of the update route: the `updated_at` the client
# loaded. Not a stored field, so never part of the payload gate.
EXPECTED_FIELD = "expected_updated_at"
_EXPECTED_NO_STRING = f"{EXPECTED_FIELD}: Input should be a valid string"
_EXPECTED_RULE = f"{EXPECTED_FIELD}: expected the updated_at this service was loaded with"
# What `to_dict()` / `to_summary()` emit: `datetime.isoformat()`, with or
# without a fraction, with an offset on Postgres and without one on SQLite
# (both UTC). `Z` is accepted for a client that normalised it.
_EXPECTED_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})?", re.ASCII
)
# The audit route: how many rows one answer holds.
AUDIT_DEFAULT_LIMIT = 100
AUDIT_MAX_LIMIT = 500
_AUDIT_PARAMS = ("service", "sent_as", "outcome", "since", "until", "before_id", "limit")


class DuplicateBody(BaseModel):
    """What a copy may differ in: its identity, never its definition."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(pattern=SERVICE_NAME_RE)]
    title: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_TITLE_MAX)
        ]
        | None
    ) = None
    destination: Annotated[str, StringConstraints(pattern=DESTINATION_NAME_RE)] | None = None
    # Strict: this flag decides whose identity reaches SAP, so only a JSON
    # boolean sets it -- never "true", 1 or anything else that coerces.
    user_context: StrictBool | None = None


class MetadataBody(BaseModel):
    """What the ``$metadata`` preview is asked for: where to read, and as whom.

    No URL, no query, no host: the host is the destination's, and the path
    is held to the rule of a stored service path.
    """

    model_config = ConfigDict(extra="forbid")

    destination: Annotated[str, StringConstraints(pattern=DESTINATION_NAME_RE)]
    service_path: StrictStr
    odata_version: Literal["v2", "v4"]
    # Strict, as in `DuplicateBody`: it decides whose identity reaches SAP.
    user_context: StrictBool = False
    # The stored service to compare with. Its pattern is checked in the
    # handler, where a name that cannot be one is the 404 of an unknown one.
    service: StrictStr | None = None

    @field_validator("service_path")
    @classmethod
    def _confined(cls, value: str) -> str:
        return confine_service_path(value)


class TestCallBody(BaseModel):
    """The one thing a test call may choose: which entity set of the STORED
    service to list. No destination, identity, path or query option: those
    are the stored service's, and any other key is refused."""

    model_config = ConfigDict(extra="forbid")

    entity_set: Annotated[StrictStr, StringConstraints(pattern=EDM_NAME_RE)] | None = None


def _refuse(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def _service_name(name: str) -> str:
    """The path's ``name`` if it can be a service name, else the same 404 an
    unknown name gets.

    Checked before any lookup or log line: a NUL byte or an oversized value
    is a driver error on Postgres, i.e. a 500 whose SQLAlchemy text carries
    the bound parameter into the log.
    """
    if not re.fullmatch(SERVICE_NAME_RE, name):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return name


async def bounded_body(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    """The raw body, at most ``limit`` bytes; 413 beyond that.

    The declared length is refused before a byte is read. The stream is
    counted as well, because a chunked body declares nothing and a declared
    length is only a claim.
    """
    too_large = HTTPException(status_code=413, detail=_TOO_LARGE)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise too_large
        chunks.append(chunk)
    return b"".join(chunks)


# The old private name, still imported by the data catalogue routes.
_bounded_body = bounded_body


async def _json_object(
    request: Request, limit: int = MAX_BODY_BYTES, *, empty_ok: bool = False
) -> dict[str, Any]:
    """The request body as a JSON object, or a 422 that says only that.
    ``empty_ok``: no body at all is ``{}`` (a route whose body is optional)."""
    raw = await bounded_body(request, limit)
    if empty_ok and not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        # ValueError covers JSONDecodeError and a body that is not UTF-8;
        # RecursionError is a body nested deeper than the parser goes.
        raise _refuse("body: expected a JSON object") from None
    if not isinstance(data, dict):
        raise _refuse("body: expected a JSON object")
    return data


def _validated(data: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_odata_service(data)
    except ValueError as e:
        raise _refuse(str(e)) from None


def _body_loc(parts: tuple[Any, ...]) -> str:
    """Where a refused body field is. A key is the client's own text -- an
    unknown key arrives here like any other, and a URL pasted where a key
    belongs would come back -- so it is named only when it has the form of
    a field name; the rule of ``agents.loc_fields``."""
    return loc_path(parts, "body")


def _model_body(model: type[_Body], data: dict[str, Any]) -> _Body:
    """``data`` as ``model``, or a 422 naming each field and its rule, never
    a value."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        # `from None`: the ValidationError carries the input in its repr.
        raise _refuse(refusal_text(exc, "body")) from None


def _duplicate_body(data: dict[str, Any]) -> DuplicateBody:
    return _model_body(DuplicateBody, data)


def _stale_write(name: str) -> str:
    """The 409 text. The name is safe to repeat: it matched the service-name
    pattern before any lookup (`_service_name`)."""
    return f"Service '{name}' was changed since it was loaded; reload it and save again"


def _expected_updated_at(value: Any, rule: str = _EXPECTED_RULE) -> datetime | None:
    """A given ``expected_updated_at`` as an aware UTC instant, or a 422.

    ``None`` (the field missing, or JSON ``null``) means the client asks for
    no check. Otherwise only a string in the format the API emits
    ``updated_at`` in; the refusal names the field and the rule, never the
    value. ``rule`` is the text of a malformed value, for a caller whose
    records are not services (the InA queries' routes).

    A value without an offset is UTC, as the stored timestamps are (SQLite
    hands them back naive, and the API emits them that way).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise _refuse(_EXPECTED_NO_STRING)
    if not _EXPECTED_RE.fullmatch(value):
        raise _refuse(rule)
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):  # month 13, offset +99:00, year 1 minus an offset
        raise _refuse(rule) from None


def _is_stale(row: ODataService, expected: datetime | None) -> bool:
    """Whether ``row`` moved on since the client loaded it (`stamp_moved`:
    instants, not texts; ``expected`` None asks for no check)."""
    return stamp_moved(row.updated_at, expected)


def _locked_service_query(name: str) -> Select[tuple[ODataService]]:
    """The service row, with an exclusive row lock where the database has one.

    No dialect switch here, as on the agent-save side
    (`agents.db.existing_odata_service_names`): SQLAlchemy sends ``FOR
    UPDATE`` to Postgres and leaves it out for SQLite, which has no row
    locks and serialises writers anyway.
    """
    return select(ODataService).where(ODataService.name == name).with_for_update()


async def _lock_odata_service(session: AsyncSession, name: str) -> ODataService | None:
    """Load the service and hold its row until the session's transaction ends."""
    return (await session.execute(_locked_service_query(name))).scalar_one_or_none()


def _copy_title(title: str) -> str:
    """``<title> (copy)``, shortened so it still fits the title limit."""
    return title[: _TITLE_MAX - len(_COPY_SUFFIX)].rstrip() + _COPY_SUFFIX


@router.get("/services", dependencies=[Depends(require_admin)])
async def api_list_odata_services() -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        rows = await list_odata_services(session)
        # One pass over the agents for the whole list.
        used_by = await odata_service_referrers(session)
        return [row.to_summary(used_by.get(row.name)) for row in rows]


@router.post(
    "/services",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
async def api_create_odata_service(request: Request) -> dict[str, Any]:
    data = _validated(await _json_object(request))
    async with SessionLocal() as session:
        try:
            row = await create_odata_service(session, data)
        except ValueError as e:  # the name is taken
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from None
        used_by = await odata_service_referrers(session, row.name)
        return row.to_dict(used_by.get(row.name))


def _live_registry() -> Any:
    """The process's registry once it holds a build, else ``None`` (nothing
    is running yet, so there is nothing to bring up to date). Looked up on
    the module at call time: the tests' seam. Imported here, not at the top:
    the registry imports the OData toolset."""
    from agents.registry import registry

    return registry if registry.loaded else None


NOT_RELOADED: dict[str, bool] = {"reloaded": False, "reload_failed": False}


async def reload_after_catalogue_change(
    names: Any, referrers: dict[str, Any], what: str
) -> dict[str, bool]:
    """Rebuild the running agents after a COMMITTED catalogue change, when
    one of the services ``names`` is in use: ``{reloaded, reload_failed}``.

    Why: the registry hands every ``builtin:odata`` toolset a copy of its
    services when it is built. Without a rebuild, an edit that closes
    something -- a service disabled, an operation switched off, a field no
    longer selectable, another identity -- stays open for the running agents
    until somebody presses Reload.

    "In use" is an agent row attaching the service (``referrers``, enabled
    or not) or the running build holding a copy of it (a service whose agent
    was detached after the last reload). A service nobody uses triggers no
    rebuild. A run in flight keeps the build it started with, as on every
    reload.

    The rows are committed before this is called. So a rebuild that fails is
    logged and answered as ``reload_failed: true``, never raised: a 500 for
    a stored change would invite a retry that cannot help. The next
    ``POST /admin/api/reload`` or restart picks the rows up.

    The rebuild reaches only the app instance that served the request. Run
    one app instance, or restart all instances after an edit that closes
    access: another instance keeps its build until it is reloaded.
    """
    outcome = await _reload_if_in_use(names, referrers, what)
    # The data catalogue graph follows the changed services (imported, or
    # dropped when no enabled agent attaches them any more); never raises.
    from agents.data_catalog.importer import rebuild_safely

    await rebuild_safely([("odata", name) for name in names], what=what)
    return outcome


def _holds_odata_service(live: Any, name: str) -> bool:
    return live.holds_odata_service(name)


async def _reload_if_in_use(
    names: Any,
    referrers: dict[str, Any],
    what: str,
    holds: Callable[[Any, str], bool] = _holds_odata_service,
) -> dict[str, bool]:
    """Rebuild when one of ``names`` is in use: an agent row names it
    (``referrers``) or the running build holds a copy of it (``holds(live,
    name)``; the InA queries' routes pass ``holds_ina_query``)."""
    live = _live_registry()
    if live is None:
        return dict(NOT_RELOADED)
    if not any(referrers.get(name) or holds(live, name) for name in names):
        return dict(NOT_RELOADED)
    return await reload_running_agents(what)


async def reload_running_agents(what: str) -> dict[str, bool]:
    """Rebuild the registry and the chat app after a COMMITTED change:
    ``{reloaded, reload_failed}``. Nothing happens while no build exists.

    The one failure contract of every save that reloads by itself (a
    catalogue service in use, an agent's ``builtin:odata`` entry): the rows
    are stored, so a rebuild that fails is logged and answered as
    ``reload_failed: true``, never raised -- with the exception's class
    name only (its text may hold a URL or a token endpoint's answer).
    """
    live = _live_registry()
    if live is None:
        return dict(NOT_RELOADED)
    try:
        await live.reload()
        from agents.chat_app import dynamic_chat_app

        dynamic_chat_app.refresh()
    except Exception as exc:  # noqa: BLE001 - the change is stored; see the docstring
        # The class only, no text and no traceback: what failed can carry a
        # database URL or what a token endpoint answered.
        logger.error(
            "odata: %s stored, but the agent reload failed (%s)", what, type(exc).__name__
        )
        return {"reloaded": False, "reload_failed": True}
    logger.info("odata: %s; running agents reloaded", what)
    return {"reloaded": True, "reload_failed": False}


@router.get("/services/{name}", dependencies=[Depends(require_admin)])
async def api_get_odata_service(name: str) -> dict[str, Any]:
    name = _service_name(name)
    async with SessionLocal() as session:
        row = await get_odata_service(session, name)
        if row is None:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        used_by = await odata_service_referrers(session, name)
        return row.to_dict(used_by.get(name))


@router.put("/services/{name}", dependencies=[Depends(require_admin)])
async def api_update_odata_service(name: str, request: Request) -> dict[str, Any]:
    """Replace a service: its definition and its identity (``destination``,
    ``user_context``: as whom agents reach SAP).

    The body is the service payload plus an optional top-level
    ``expected_updated_at``: the ``updated_at`` string exactly as the list
    or detail answer the client is editing carried it. **A UI must send
    it.** When it is there, the service is replaced only if it still has
    that ``updated_at`` (compared as instants, so the string a client got
    back always matches an unchanged row); otherwise the answer is 409
    (`_stale_write`) and nothing changes -- a save from an older tab cannot
    replace what a newer one stored, nor put an identity change on top of a
    state the admin never saw. Without the field, or with ``null``, the
    route replaces unconditionally, as it always did (API clients,
    scripts); each such save is one WARNING line with the service and the
    caller's principal (never the body), so a check that is silently off
    shows in the log. A value that is no string, or no such timestamp, is a
    422 naming the field.

    Order of the answers: payload refusals (422), then the field's own 422,
    unknown service (404), another name in the body (422), stale (409).

    The answer is the service as THIS save wrote it, with its NEW
    ``updated_at`` (always later than the previous one, also for a save
    that changed no field), to be sent as ``expected_updated_at`` of the
    next save. It is read back -- the row and its referrers -- inside the
    transaction, under the lock, and only then committed. Read after the
    commit it could be another writer's state: the client would hold a
    valid stamp for content it never saw and overwrite it without a 409
    (and a delete in between would turn a stored save into a 500). An error
    while reading it is an error answer for a write that was rolled back.

    Lock, compare, write, in one transaction, like the delete route below:
    the row is read ``FOR UPDATE`` and the comparison is made on that read.
    Race-free on Postgres under READ COMMITTED: of two saves that loaded the
    same ``updated_at``, the second waits at the locked read until the first
    commits, and is then handed the committed row (a locking read re-reads a
    row it waited for; the ``name`` it selects by never changes), so it
    compares against the first save's ``updated_at`` and answers 409. A
    conditional ``UPDATE ... WHERE updated_at = :expected`` would need the
    client's text to equal the stored value exactly, which it does not on
    SQLite (the column default writes whole seconds as text). SQLite has no
    row locks; there `begin_exclusive_write` makes the transaction a writer
    before the read, to the same effect.

    No deadlock, for the reason given at the delete route: this transaction
    waits for this one row before it holds anything.

    After the commit the running agents are rebuilt when the service is in
    use (`reload_after_catalogue_change`), so the save applies to the next
    run without a manual reload. The answer carries ``reloaded`` and
    ``reload_failed`` (both ``false`` for a service nobody uses); a rebuild
    that fails leaves the save stored and answers 200 with
    ``reload_failed: true``.
    """
    name = _service_name(name)
    body = await _json_object(request)
    given = body.pop(EXPECTED_FIELD, None)
    data = _validated(body)
    expected = _expected_updated_at(given)
    async with SessionLocal() as session:
        await begin_exclusive_write(session)
        row = await _lock_odata_service(session, name)
        if row is None:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        if data["name"] != row.name:
            # Before the stale answer: a rename is wrong whatever was loaded.
            raise _refuse("name cannot be changed; duplicate the service instead")
        if _is_stale(row, expected):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_stale_write(name))
        if expected is None:
            # The lock stays opt-in (a script may leave the field out), but a
            # replace that can overwrite a concurrent edit is worth a WARNING.
            # The service name and the principal, nothing of the body.
            logger.warning(
                "odata service '%s' replaced without %s (no stale-write check) by %s",
                name,
                EXPECTED_FIELD,
                current_principal.get() or "unknown principal",
            )
        try:
            # Flushed and re-read from the database, not committed yet.
            row = await update_odata_service(session, row, data, commit=False)
        except ValueError as e:  # a different name in the body
            raise _refuse(str(e)) from None
        used_by = await odata_service_referrers(session, name)
        answer = row.to_dict(used_by.get(name))
        await session.commit()
    answer.update(
        await reload_after_catalogue_change([name], used_by, f"service '{name}' updated")
    )
    return answer


@router.delete(
    "/services/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin)],
)
async def api_delete_odata_service(name: str, response: Response) -> None:
    """Delete a service nobody attaches.

    Unlike a skill, a service is not detached from its agents: an agent
    that lost its only service would be saved in a state it cannot run in.
    The admin removes it from the agents first; disabled agents count,
    because turning one back on would break it.

    Lock, check, delete, in one transaction. An agent save takes a shared
    lock on the services it attaches before it writes the agent
    (`agents.admin._unknown_odata_services`), so the two exclude each other
    on the service row:

    - the save got there first: the lock below waits for its commit, and the
      referrer check, a new statement, then sees that agent -> 409;
    - the delete got there first: the save waits, then no longer finds the
      row and refuses the agent ("unknown OData service").

    Checking before locking would let a delete that had passed its check
    wait out the save and still go through. The check relies on READ
    COMMITTED (the Postgres default, which the engine keeps): under a
    transaction-wide snapshot it would not see the agent it waited for.

    No deadlock: this transaction waits only for this one row, before it
    holds anything. Once it has the lock, the agent read takes no row lock
    and the delete is of the row it already holds, so nothing a save holds
    can make it wait while a save waits for it.

    No ``expected_updated_at`` here: the stale-write check is the update
    route's alone.

    A deleted service has no referrers, but the running build may still hold
    a copy of it (an agent detached it after the last reload; saving an
    agent does not reload). Then the agents are rebuilt after the commit
    (`reload_after_catalogue_change`). The 204 has no body, so the outcome
    is in the headers ``X-OData-Reloaded`` and ``X-OData-Reload-Failed``
    (``true`` / ``false``).
    """
    name = _service_name(name)
    async with SessionLocal() as session:
        row = await _lock_odata_service(session, name)
        if row is None:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        referrers = (await odata_service_referrers(session, name)).get(name, [])
        if referrers:
            agents = ", ".join(f"'{r['agent']}'" for r in referrers)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Service '{name}' is used by agent(s) {agents}",
            )
        await delete_odata_service(session, row)
    outcome = await reload_after_catalogue_change([name], {}, f"service '{name}' deleted")
    response.headers["X-OData-Reloaded"] = str(outcome["reloaded"]).lower()
    response.headers["X-OData-Reload-Failed"] = str(outcome["reload_failed"]).lower()


@router.post(
    "/services/{name}/duplicate",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
async def api_duplicate_odata_service(name: str, request: Request) -> dict[str, Any]:
    """Copy a service under a new name, e.g. the same definition through a
    technical-user destination for scheduled runs. The copy goes through the
    same gate as a new service."""
    name = _service_name(name)
    body = _duplicate_body(await _json_object(request))
    async with SessionLocal() as session:
        source = await get_odata_service(session, name)
        if source is None:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        data = source.to_export()
        data["name"] = body.name
        data["title"] = body.title if body.title is not None else _copy_title(source.title)
        if body.destination is not None:
            data["destination"] = body.destination
        if body.user_context is not None:
            data["user_context"] = body.user_context
        try:
            row = await create_odata_service(session, _validated(data))
        except ValueError as e:  # the name is taken
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from None
        return row.to_dict([])


@router.post("/metadata", dependencies=[Depends(require_admin)])
async def api_preview_odata_metadata(request: Request) -> dict[str, Any]:
    """Read a service's ``$metadata`` and answer what it offers. A PREVIEW:
    nothing is stored and no catalogue service changes; the admin picks from
    the answer and saves through the create or update route.

    Body (JSON object, at most ``METADATA_BODY_BYTES``; any other key is a
    422, and a refusal names the field and the rule, never the value):
    ``destination`` (a destination name), ``service_path`` (the rule of a
    stored service path: absolute, no query, fragment, ``..`` or scheme),
    ``odata_version`` (``v2`` | ``v4``), ``user_context`` (a JSON boolean,
    default false) and optionally ``service``: the name of a stored
    catalogue service to compare with (``null`` = none).

    The app then sends ONE request, ``GET <destination><service_path>/
    $metadata`` -- no URL, query or host from the client, no redirect
    followed, no retry, nothing cached (``agents.odata.preview``). With
    ``user_context`` true it is sent as the admin who calls this route (the
    request's bound JWT through the destination); without a bound JWT the
    answer is 424 and nothing is sent. With ``user_context`` false the
    destination's own credential is used. When ``user_context`` is true
    but the destination's authentication type propagates no user, the
    answer says so in ``warnings`` (code ``technical_credential``).

    Answer (``preview.build_preview``): ``{fetched_at, entity_sets,
    operations, skipped, removed_entity_sets, removed_operations,
    removed_complete, skipped_stored_entity_sets, summary, truncated,
    totals, warnings}``: names, types and labels. ``removed_entity_sets``,
    ``removed_operations`` and their counts in ``summary`` are ``null``
    when ``removed_complete`` is false (the document was not read to its
    end: unknown, not none). ``skipped_stored_entity_sets`` (``{name,
    reason}``) are stored entity sets the document still declares but the
    parser left out; they are not "removed". A ``skipped`` entry is
    ``{kind, entity_set, position, reason, entity_type}``. What the
    service DECLARES sits under ``declared``
    (per field: ``filterable`` / ``creatable`` / ``updatable``; per entity
    set: ``creatable`` / ``updatable`` / ``deletable``), and an operation's
    ``suggested: {changes_data, known}`` is a suggestion (``known`` false:
    nothing is known, treated as changing). No key of a field, entity set
    or operation is called ``selectable``, ``filterable``, ``writable`` or
    ``enabled``: nothing is enabled here. With ``service``, each entity set
    has a ``status`` (``new`` | ``in_service`` | ``changed``) with
    ``new_fields``, ``removed_fields``, ``changed_types`` (field names) and
    ``changed_keys``, and the top level names stored entity sets and
    operations that are gone from the document -- all compared with the
    STORED definition read here, whose hints, examples and switches are
    never part of the answer.

    Refusals, in this order: 413 / 422 body (an unknown key is named only
    when it looks like a field name); 404 ``Service not found``
    (``service`` names none, or cannot be a name) -- before anything is
    fetched; then, each with a stable code in the ``X-OData-Error`` header:
    429 ``busy`` (``preview.MAX_CONCURRENT_PREVIEWS`` are running); 422
    ``invalid_path``; 424 ``user_token_required``; 502
    ``destination_error`` (for an OnPremise destination that cannot go
    through the connectivity proxy the detail is a fixed text that says
    what to change), ``proxy_refused`` (a 407 of the connectivity proxy:
    what to check, never the proxy's own answer), ``unreachable``,
    ``redirect``, ``sap_error`` (SAP's short code and message),
    ``not_xml`` (a sign-in page, a compressed answer), ``too_large``; 504
    ``timeout`` (fetch plus parse, ``preview.PREVIEW_BUDGET_SECONDS``); 422
    ``invalid_metadata`` (the parser's fixed text, e.g. a version mismatch
    or a document over its work budget); 500 ``preview_failed`` (a defect:
    fixed text, the exception's type in the log).

    ``preview.run_preview`` writes the one log line: what was asked, the
    caller's principal, how the destination was resolved, the outcome,
    bytes and duration -- no content.

    The body is parsed whatever its ``Content-Type``; the cross-site guard
    of this route is the Origin check of ``JWTBindingMiddleware``.
    """
    body = _model_body(MetadataBody, await _json_object(request, METADATA_BODY_BYTES))
    stored: dict[str, Any] | None = None
    if body.service is not None:
        name = _service_name(body.service)
        async with SessionLocal() as session:
            row = await get_odata_service(session, name)
            if row is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            stored = row.definition
    try:
        return await preview.run_preview(
            body.destination, body.service_path, body.odata_version, body.user_context, stored
        )
    except preview.PreviewError as exc:
        raise HTTPException(
            status_code=exc.status, detail=exc.detail, headers={ERROR_HEADER: exc.code}
        ) from None


@router.post("/services/{name}/test", dependencies=[Depends(require_admin)])
async def api_test_odata_service(name: str, request: Request) -> dict[str, Any]:
    """Test a STORED service with one read: do its destination, identity and
    service path work? A read, and a TEST: nothing is stored or changed, no
    audit row is written, and the answer never holds a row, a field value or
    a key (``agents.odata.testcall``). A disabled service may be tested --
    that is what an admin does before enabling it.

    Body: optional. A JSON object (at most ``TEST_BODY_BYTES``) with at most
    ``entity_set``: the name of an entity set OF THIS SERVICE to try. Any
    other key is a 422; nothing in a request changes the destination, the
    identity, the path or a query option.

    What is sent, once (no retry, no redirect or paging link followed): the
    agent tools' own ``list`` of the entity set -- the named one, else the
    first that has ``list`` enabled -- with ``$top=1`` and every selectable
    field in ``$select``. When no entity set has ``list`` enabled, only the
    beginning of ``<service_path>/$metadata`` is fetched (``read:
    "metadata"``, warning ``no_list_entity_set``): reachability and sign-on,
    no data read. With the service's ``user_context`` on, the request runs
    as the admin who calls this route (the request's bound JWT through the
    destination); otherwise with the destination's own credential.

    Answer, HTTP 200 whenever the test ran or could be judged, also when it
    FAILED (a 401/403 of SAP is ``status`` in the answer, never this
    route's): ``{ok, code, status, duration_ms, service, enabled, read,
    target, rows, identity, per_user, destination, auth_type, proxy_type,
    message, warnings}``. ``code`` is ``null`` when ``ok``, else one of
    ``sap_error`` (``message`` = ``HTTP <n> from the OData service: <SAP's
    code>: <SAP's text>``, one line, capped, URLs masked), ``redirect``,
    ``unexpected_answer`` (a sign-in page at 200, another shape),
    ``unreachable``, ``timeout`` (``preview.PREVIEW_BUDGET_SECONDS``),
    ``destination_error`` (nothing sent; for an OnPremise destination that
    cannot go through the connectivity proxy the message is a fixed text
    that says what to change), ``proxy_refused`` (a 407 of the connectivity
    proxy: what to check, never the proxy's own answer),
    ``invalid_definition`` (the stored service cannot be read; nothing
    sent), a catalogue code of ``ODataClient.check_read`` (nothing sent),
    ``test_failed`` (a defect: fixed text). ``warnings`` is a list of
    ``{code, message}``: ``service_disabled``, ``technical_credential``
    (``user_context`` on, but the destination's type propagates no user),
    ``no_list_entity_set``, ``paging_not_followed``.

    Refusals, in this order: 404 ``Service not found`` (before the body is
    looked at); 413 / 422 body; then, each with a stable code in the
    ``X-OData-Error`` header: 422 ``unknown_target`` (not an entity set of
    this service) or ``operation_disabled`` (``list`` is not enabled for
    it); 429 ``busy`` (the slots are shared with the ``$metadata``
    preview); 424 ``user_token_required`` (``user_context`` on and no JWT
    bound: nothing is resolved or sent). ``testcall.run_test_call`` writes
    the one log line: the service, the caller's principal, how the
    destination was resolved, the outcome -- no content, no SAP text.
    """
    name = _service_name(name)
    async with SessionLocal() as session:
        row = await get_odata_service(session, name)
        if row is None:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        service = row.to_export()
    # The session is closed: nothing is held while SAP is asked.
    body = _model_body(
        TestCallBody, await _json_object(request, TEST_BODY_BYTES, empty_ok=True)
    )
    try:
        return await testcall.run_test_call(service, body.entity_set)
    except preview.PreviewError as exc:
        raise HTTPException(
            status_code=exc.status, detail=exc.detail, headers={ERROR_HEADER: exc.code}
        ) from None


@router.get("/destinations", dependencies=[Depends(require_admin)])
async def api_list_odata_destinations(request: Request, response: Response) -> dict[str, Any]:
    """The destinations a catalogue service can name, for the admin UI's
    dropdown: those of the bound destination service instance and of the
    subaccount, asked for on every call (nothing is cached). Read-only.

    Answer (``agents.odata.destinations.list_destinations``)::

        {"items": [...], "truncated": bool, "skipped": int, "warnings": [...]}

    Each item is ``name``, ``description``, ``type``, ``proxy_type``,
    ``authentication``, ``level``, ``user_propagating``, ``usable``,
    ``reason``, ``notes`` and ``shadows_subaccount`` -- and nothing else of
    the destination: no URL, no user, no credential, no other property.

    A 200 always carries a list that can be offered, possibly with one
    ``level_unavailable`` warning. When there is no list at all the answer
    is an error with a fixed text and a stable code in ``X-OData-Error``,
    and the UI falls back to typing the name: 503 ``no_destination_service``
    (no binding), 502 ``token_failed``, 502 ``list_failed`` (neither level
    answered), 504 ``timeout``. The route takes no query parameter (422,
    never echoed).
    """
    if request.query_params.keys():
        refused = _refuse("query: this route takes no parameters")
        refused.headers = {"Cache-Control": "no-store"}
        raise refused
    response.headers["Cache-Control"] = "no-store"
    try:
        return await destinations.list_destinations()
    except destinations.ListError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail=exc.detail,
            headers={ERROR_HEADER: exc.code, "Cache-Control": "no-store"},
        ) from None


def _audit_moment(name: str, raw: str) -> datetime:
    """An ISO 8601 query value as a UTC moment, or a 422 that names ``name``."""
    try:
        if len(raw) > 40 or not raw.isascii():
            raise ValueError
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        # Without an offset it is UTC, like the stored timestamps.
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        # Inside the try: a date at the edge of the calendar with an offset
        # (0001-01-01T00:00:00+14:00) overflows here, with OverflowError.
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise _refuse(
            f"{name}: an ISO 8601 date or date-time, e.g. 2026-01-31T00:00:00Z"
        ) from None


def _audit_filters(request: Request) -> dict[str, Any]:
    """The query parameters of the audit route, checked one by one.

    Read from the request and validated here, like the bodies above: a
    refusal names the parameter and the rule, never the value.
    """
    params = request.query_params
    if any(name not in _AUDIT_PARAMS for name in params.keys()):
        raise _refuse("query: only " + ", ".join(_AUDIT_PARAMS) + " are known")
    if any(len(params.getlist(name)) > 1 for name in _AUDIT_PARAMS):
        raise _refuse("query: a parameter may be given once")
    filters: dict[str, Any] = {"limit": AUDIT_DEFAULT_LIMIT}
    service = params.get("service")
    if service is not None:
        if not re.fullmatch(SERVICE_NAME_RE, service):
            raise _refuse("service: not a service name")
        filters["service"] = service
    sent_as = params.get("sent_as")
    if sent_as is not None:
        width = ODataAuditLog.__table__.c.sent_as.type.length
        if not 1 <= len(sent_as) <= width or not sent_as.isprintable():
            raise _refuse(f"sent_as: 1 to {width} printable characters")
        filters["sent_as"] = sent_as
    outcome = params.get("outcome")
    if outcome is not None:
        if outcome not in ODATA_AUDIT_OUTCOMES:
            raise _refuse("outcome: one of " + ", ".join(ODATA_AUDIT_OUTCOMES))
        filters["outcome"] = outcome
    for name in ("since", "until"):
        raw = params.get(name)
        if raw is not None:
            filters[name] = _audit_moment(name, raw)
    before_id = params.get("before_id")
    if before_id is not None:
        # At most 10 digits and no more than the id column holds on
        # Postgres (`AUDIT_MAX_ID`): a larger value is a driver error there.
        if not (before_id.isascii() and before_id.isdigit() and len(before_id) <= 10) or not (
            1 <= int(before_id) <= AUDIT_MAX_ID
        ):
            raise _refuse(
                f"before_id: the id of an audit row (an integer from 1 to {AUDIT_MAX_ID})"
            )
        filters["before_id"] = int(before_id)
    limit = params.get("limit")
    if limit is not None:
        if not (limit.isascii() and limit.isdigit() and len(limit) <= 4) or not (
            1 <= int(limit) <= AUDIT_MAX_LIMIT
        ):
            raise _refuse(f"limit: an integer from 1 to {AUDIT_MAX_LIMIT}")
        filters["limit"] = int(limit)
    return filters


@router.get("/audit", dependencies=[Depends(require_admin)])
async def api_list_odata_audit(request: Request) -> dict[str, Any]:
    """The write audit log of ``builtin:odata``, newest first. Read-only:
    there is no route that writes, changes or deletes an audit row.

    Query parameters, all optional: the exact matches ``service`` (a
    service name), ``sent_as`` (whose credential SAP saw) and ``outcome``
    (``intent``, ``ok``, ``refused``, ``sap_error``, ``unknown``,
    ``cancelled``); ``since`` / ``until`` (ISO 8601; rows recorded at or
    after / at or before it, UTC when it has no offset); ``before_id``
    (rows with a smaller id; 1 to ``AUDIT_MAX_ID``, what the id column
    holds) and ``limit`` (1 to ``AUDIT_MAX_LIMIT``, default
    ``AUDIT_DEFAULT_LIMIT``). Any other parameter is a 422.
    ``sent_as`` matches the STORED form: a value longer than its column is
    stored cut (``agents.odata.audit._fit``: a prefix, ``~`` and a digest),
    and such a row is found only by that stored, cut text -- not by the
    full value and not by a prefix of it.
    An unencoded ``+`` in ``since`` / ``until`` arrives as a space and is
    refused: write the offset as ``%2B02:00``, or use ``Z``.

    Answer: ``{"items": [row], "limit": n, "more": bool}``, newest first by
    id (the order in which the intents were recorded). Paging: while
    ``more`` is true, ask again with the same filters and ``before_id`` =
    the ``id`` of the last item; every row of a filter is reachable that
    way, however many there are. One exception, on Postgres: ids are handed
    out when a row is inserted, not when it commits, so a row committed
    late can have a smaller id than rows a page already showed, and
    ``before_id`` paging that had passed its place does not come back to
    it. To be sure of a complete picture, read again from the top (without
    ``before_id``).
    A row is ``ODataAuditLog.to_dict()``: ids and timestamps, agent, run id,
    service, target, operation, ``key`` and ``created_key`` WITH their
    values, the body field NAMES, phase, outcome, HTTP status, ``sent_as``,
    ``run_principal`` and the token digest. A row whose outcome is still
    ``intent`` has ``phase: null``: the write MAY have been sent (see the
    docstring of ``agents.odata.audit``). A call that ends as "audit not
    confirmed" (its intent could not be stored in time) can take up to the
    intent timeout plus the bound of the close that follows
    (``agents.odata.tools.AUDIT_INTENT_TIMEOUT_SECONDS`` +
    ``AUDIT_RESULT_TIMEOUT_SECONDS``) before its row reads ``refused``;
    until then it lists as ``intent``.

    The table can hold personal data -- key values name an entity (which
    can be a person's), principals name users -- so the route is for admins
    only and the rows are purged by age (``ODATA_AUDIT_RETENTION_DAYS``).
    """
    filters = _audit_filters(request)
    limit = filters.pop("limit")
    async with SessionLocal() as session:
        rows = await list_odata_audit(session, **filters, limit=limit + 1)
        return {
            "items": [row.to_dict() for row in rows[:limit]],
            "limit": limit,
            "more": len(rows) > limit,
        }
