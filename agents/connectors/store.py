"""The connector catalogue on the database: CRUD, the secret, users'
enablement, the ``share_tools`` mirror and the reach rule of an agent save.

**Every write goes through the reading of ``agents.connectors.config``**, so a
caller without the admin routes (the bundle import, the migration, a script)
cannot store what the gate refuses. Refusals are
``ConnectorConfigError("<field>: <rule>")`` with a fixed text; a slug clash or
a slug / type change is :class:`ConnectorConflict` (a route answers 409), a
moved ``updated_at`` is ``agents.db.StaleRow`` (409 "The connector was changed
meanwhile: reload it", :data:`STALE_TEXT`).

**The secret** (``secret_json``) is read by :func:`secret_of` only: the column
is deferred with raiseload, so a row loaded by any other function cannot hand
it out, and :func:`to_dict` / :func:`to_export` say ``has_secret`` instead.
It is written by an explicit UPDATE. A secret that the new configuration no
longer needs (an ``mcp`` entry moved from a manual client to DCR) is dropped.

**Statements** run on SQLite, Postgres and HANA: no ``RETURNING``, no ``Text``
column compared, ordered or grouped, ``IN`` lists in chunks of 500. An update
serialises like the catalogue updates of ``agents.db`` (``begin_exclusive_write``
on SQLite, the row ``FOR UPDATE`` on Postgres and HANA, then ``stamp_moved``).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agents.connectors import config as cc
from agents.connectors.types import get_type
from agents.db import (
    AgentConfig,
    ChatConfirmation,
    ChatUserConnector,
    Connector,
    McpOAuthToken,
    StaleRow,
    _begin_before_savepoint,
    as_utc,
    begin_exclusive_write,
    get_agent_by_name,
    has_row_locks,
    list_agents,
    next_stamp,
    stamp_moved,
)

logger = logging.getLogger(__name__)

MAX_ENABLED = 10
SLUG_TAKEN = "a connector of this slug exists"
FIXED_FIELDS = "The slug and type of a connector cannot change"
STALE_TEXT = "The connector was changed meanwhile: reload it"
NOT_FOUND = "No such connector"
ENABLE_LIMIT_TEXT = f"You can enable at most {MAX_ENABLED} connectors"
SECRET_FOR_NEW_SIGN_IN = "secret: required when the sign-in settings change"
SECRET_NOT_STORED = "the secret could not be stored"
# The outcome of a pending confirmation whose connector was deleted.
REMOVED_OUTCOME = "connector_removed"

_FIELD_ORDER = ("slug", "type", "name", "description", "enabled", "audience", "config")
_CREATE_KEYS = (*_FIELD_ORDER, "secret")
_UPDATE_KEYS = ("name", "description", "enabled", "audience", "config", "secret")
_CHUNK = 500


class ConnectorConflict(ValueError):
    """A slug that is taken, or a slug / type change (409)."""


class ConnectorNotFound(LookupError):
    """No such entry, or not one this user may see (404 ``No such connector``)."""


class EnableLimit(ValueError):
    """The user has :data:`MAX_ENABLED` connectors enabled already (409)."""


class ConnectorStoreError(RuntimeError):
    """A database error on a statement that binds the secret, with the fixed
    :data:`SECRET_NOT_STORED` and no cause (a route answers 503)."""


# What makes a sign-in: the fields a stored secret belongs to, per type.
_IDENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    "mcp": ("url", "auth_mode", "oauth", "destination"),
    "outlook_mail": ("tenant", "client_id"),
    "outlook_calendar": ("tenant", "client_id"),
    "gmail": ("client_id",),
    "teams": ("tenant", "client_id"),
    "sharepoint": ("tenant", "client_id"),
}


def sign_in_identity(type_: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a configuration its stored secret belongs to (``mcp``: the
    URL, the auth mode, the OAuth block with its token and authorize URLs and
    client id, the destination; Microsoft: tenant and client id; Google: the
    client id). A change of it needs a new secret in the same write; the
    OAuth ``scope`` is not part of it (it does not move the secret)."""
    identity = {key: config.get(key) for key in _IDENTITY_FIELDS.get(type_, ())}
    if isinstance(identity.get("oauth"), Mapping):
        identity["oauth"] = {key: value for key, value in identity["oauth"].items()
                             if key != "scope"}
    return identity


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------
def _iso(value: datetime | None) -> str | None:
    utc = as_utc(value)
    return None if utc is None else utc.isoformat().replace("+00:00", "Z")


def config_of(row: Connector) -> dict[str, Any]:
    """The stored configuration; a row that does not parse reads as ``{}``."""
    try:
        value = json.loads(row.config_json or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def to_dict(row: Connector) -> dict[str, Any]:
    """The admin's view of an entry; never the secret (``has_secret``)."""
    return {
        "id": row.id,
        "slug": row.slug,
        "type": row.type,
        "name": row.name,
        "description": row.description,
        "enabled": bool(row.enabled),
        "audience": row.audience,
        "config": config_of(row),
        "has_secret": bool(row.has_secret),
        "created_by": row.created_by,
        "updated_by": row.updated_by,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def to_export(row: Connector) -> dict[str, Any]:
    """An entry as a configuration bundle carries it: by slug, without the
    secret (``has_secret`` tells the importing side one is needed)."""
    return {
        "slug": row.slug,
        "type": row.type,
        "name": row.name,
        "description": row.description,
        "enabled": bool(row.enabled),
        "audience": row.audience,
        "config": config_of(row),
        "has_secret": bool(row.has_secret),
    }


def sign_in_key_of(row: Connector) -> str | None:
    """The token key of an entry's sign-in (``types.ConnectorType.sign_in_key``),
    or None; a row whose type or configuration no longer reads has none."""
    try:
        return get_type(row.type).sign_in_key(config_of(row))
    except (ValueError, KeyError):
        return None


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
async def list_connectors(session: AsyncSession) -> list[Connector]:
    """Every entry, by slug (never the secret)."""
    result = await session.execute(select(Connector).order_by(Connector.slug))
    return list(result.scalars().all())


async def get_connector(session: AsyncSession, connector_id: str) -> Connector | None:
    result = await session.execute(select(Connector).where(Connector.id == connector_id))
    return result.scalar_one_or_none()


async def get_connector_by_slug(session: AsyncSession, slug: str) -> Connector | None:
    result = await session.execute(select(Connector).where(Connector.slug == slug))
    return result.scalar_one_or_none()


async def secret_of(session: AsyncSession, connector_id: str) -> dict[str, Any] | None:
    """The one read of an entry's secret: for the sign-in and the executors,
    never for an answer."""
    result = await session.execute(
        select(Connector.secret_json).where(Connector.id == connector_id))
    raw = result.scalar_one_or_none()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        logger.warning("connector %s: its stored secret does not read", connector_id)
        return None
    return value if isinstance(value, dict) else None


# ---------------------------------------------------------------------------
# Field reading of a write
# ---------------------------------------------------------------------------
def _clean(data: Any, type_: str | None, *, keys: tuple[str, ...]) -> dict[str, Any]:
    """The checked fields of a create (``type_`` None: read from ``data``) or
    an update; every field required but ``secret``."""
    if not isinstance(data, Mapping):
        raise cc.ConnectorConfigError("body: must be an object")
    if set(data) - set(keys):
        raise cc.ConnectorConfigError("body: holds a key a connector does not have")
    for key in keys:
        if key != "secret" and key not in data:
            raise cc.ConnectorConfigError(f"{key}: required")
    fields: dict[str, Any] = {}
    if "slug" in keys:
        fields["slug"] = cc.check_slug(data["slug"])
        type_ = cc.check_type(data["type"])
    assert type_ is not None
    fields["type"] = type_
    fields["name"] = cc.check_name(data["name"])
    fields["description"] = cc.check_description(data["description"])
    fields["enabled"] = cc.check_enabled(data["enabled"])
    fields["audience"] = cc.check_audience(data["audience"])
    kind = get_type(type_)
    fields["config"] = kind.check_config(data["config"])
    # None (or no key) keeps what is stored; an object replaces it.
    fields["secret"] = kind.check_secret(fields["config"], data.get("secret"))
    return fields


async def _check_agent_tools(session: AsyncSession, fields: dict[str, Any]) -> None:
    """An ``agent_tools`` entry names an existing admin agent; when it is
    enabled, that agent may hold no never-connector and no sending entry
    (`config.agent_tools_problem`); an advanced agent is offered to advanced
    users only. A disabled entry may name any agent (the migration lists such
    entries for the admin)."""
    if fields["type"] != "agent_tools":
        return
    agent = await get_agent_by_name(session, fields["config"]["agent"])
    if agent is None:
        raise cc.ConnectorConfigError("config.agent: no admin agent of this name")
    if fields["enabled"]:
        problem = cc.agent_tools_problem(agent.mcp_servers)
        if problem:
            raise cc.ConnectorConfigError(f"config.agent: {problem}")
    if fields["audience"] == "everyone" and (agent.tier or "basic") == "advanced":
        raise cc.ConnectorConfigError(
            "audience: must be advanced: the agent is of tier advanced")


def _named_agent(type_: str, config: dict[str, Any]) -> set[str]:
    agent = config.get("agent") if type_ == "agent_tools" else None
    return {agent} if isinstance(agent, str) else set()


def _secret_required(fields: dict[str, Any], has_secret: bool) -> None:
    if fields["enabled"] and get_type(fields["type"]).needs_secret(fields["config"]) \
            and not has_secret:
        raise cc.ConnectorConfigError("secret: required to enable this connector")


async def _finish(session: AsyncSession, row: Connector, commit: bool) -> Connector:
    if commit:
        await session.commit()
    else:
        await session.flush()
    await session.refresh(row)
    return row


# ---------------------------------------------------------------------------
# Create, update, delete
# ---------------------------------------------------------------------------
async def create_connector(
    session: AsyncSession, data: Any, *, principal: str | None, commit: bool = True,
) -> Connector:
    """Store a new entry (``slug``, ``type``, ``name``, ``description``,
    ``enabled``, ``audience``, ``config`` and an optional ``secret``).

    A taken slug is ``ConnectorConflict(SLUG_TAKEN)``: the lookup gives the
    answer, the unique constraint closes the race, and the insert runs in a
    SAVEPOINT so a caller with ``commit=False`` (an import) loses only this
    row when it loses that race.
    """
    fields = _clean(data, None, keys=_CREATE_KEYS)
    _secret_required(fields, fields["secret"] is not None)
    await _check_agent_tools(session, fields)
    if await get_connector_by_slug(session, fields["slug"]) is not None:
        raise ConnectorConflict(SLUG_TAKEN)
    now = datetime.now(timezone.utc)
    row = Connector(
        slug=fields["slug"], type=fields["type"], name=fields["name"],
        description=fields["description"], enabled=1 if fields["enabled"] else 0,
        audience=fields["audience"], config_json=json.dumps(fields["config"]),
        secret_json=json.dumps(fields["secret"]) if fields["secret"] else None,
        created_by=principal, updated_by=principal, created_at=now, updated_at=now,
    )
    await _begin_before_savepoint(session)
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        # `from None`: the IntegrityError carries the statement and its values.
        raise ConnectorConflict(SLUG_TAKEN) from None
    except SQLAlchemyError:
        # The insert binds the secret: never its text, never its cause.
        raise ConnectorStoreError(SECRET_NOT_STORED) from None
    await sync_share_tools(session, _named_agent(fields["type"], fields["config"]))
    return await _finish(session, row, commit)


def _expected_stamp(value: Any) -> datetime | None:
    try:
        return as_utc(value)
    except (TypeError, ValueError):
        raise cc.ConnectorConfigError("expected_updated_at: must be a timestamp") from None


async def update_connector(
    session: AsyncSession,
    connector_id: str,
    data: Any,
    *,
    principal: str | None,
    expected_updated_at: Any = None,
    commit: bool = True,
    write_locked: bool = False,
) -> Connector | None:
    """Replace ``name``, ``description``, ``enabled``, ``audience`` and
    ``config`` of an entry (all required), and its secret when ``data`` holds
    one (absent or ``None`` keeps it). None for an unknown id.

    ``slug`` or ``type`` in ``data`` is ``ConnectorConflict(FIXED_FIELDS)``.
    With ``expected_updated_at`` (a datetime or the ISO text of an answer) the
    write happens only while the stored stamp is that instant, else
    ``StaleRow``; ``None`` is unconditional (imports, the migration: the
    route requires the stamp). ``write_locked``: the caller already holds the
    write lock, as for ``agents.db.update_ina_query``.
    """
    if isinstance(data, Mapping) and ("slug" in data or "type" in data):
        raise ConnectorConflict(FIXED_FIELDS)
    expected = _expected_stamp(expected_updated_at)
    if not write_locked:
        await begin_exclusive_write(session)
    query = (select(Connector).where(Connector.id == connector_id).with_for_update()
             .execution_options(populate_existing=True))
    row = (await session.execute(query)).scalar_one_or_none()
    if row is None:
        return None
    if stamp_moved(row.updated_at, expected):
        raise StaleRow()
    stored = config_of(row)
    before = _named_agent(row.type, stored)
    old_key = sign_in_key_of(row)
    fields = _clean(data, row.type, keys=_UPDATE_KEYS)
    kind = get_type(row.type)
    keeps_secret = kind.needs_secret(fields["config"])
    # Read before the flush below: it expires the expression attribute.
    had_secret = bool(row.has_secret)
    if keeps_secret and had_secret and fields["secret"] is None \
            and sign_in_identity(row.type, stored) != sign_in_identity(row.type, fields["config"]):
        # The stored secret belongs to the sign-in it was entered for: an
        # admin who cannot read it must not be able to point it elsewhere.
        raise cc.ConnectorConfigError(SECRET_FOR_NEW_SIGN_IN)
    _secret_required(fields, fields["secret"] is not None or (keeps_secret and had_secret))
    await _check_agent_tools(session, fields)
    row.name = fields["name"]
    row.description = fields["description"]
    row.enabled = 1 if fields["enabled"] else 0
    row.audience = fields["audience"]
    row.config_json = json.dumps(fields["config"])
    row.updated_by = principal
    row.updated_at = next_stamp(row.updated_at)
    await session.flush()
    if fields["secret"] is not None:
        await _write_secret(session, row.id, json.dumps(fields["secret"]))
    elif not keeps_secret and had_secret:
        await _write_secret(session, row.id, None)
    new_key = sign_in_key_of(row)
    if old_key and old_key != new_key and not await _sign_in_key_in_use(session, old_key):
        # Every user's tokens of the old sign-in: nothing signs in with them now.
        await session.execute(delete(McpOAuthToken).where(McpOAuthToken.server_key == old_key))
    await sync_share_tools(session, before | _named_agent(row.type, fields["config"]))
    return await _finish(session, row, commit)


async def _write_secret(session: AsyncSession, connector_id: str, value: str | None) -> None:
    """The one UPDATE of a stored secret. A database error carries the bound
    values in its text, so it leaves as :class:`ConnectorStoreError` with a
    fixed text and without its cause."""
    try:
        await session.execute(update(Connector).where(Connector.id == connector_id)
                              .values(secret_json=value))
    except SQLAlchemyError:
        raise ConnectorStoreError(SECRET_NOT_STORED) from None


async def _sign_in_key_in_use(session: AsyncSession, key: str) -> bool:
    """Whether another entry, or an admin agent's oauth2 server (an ``mcp``
    entry keys by URL as those do), still signs in under ``key``."""
    for other in await list_connectors(session):
        if sign_in_key_of(other) == key:
            return True
    if key.startswith("connector:"):
        return False
    from agents.oauth2 import normalize_mcp_url

    for agent in await list_agents(session):
        for server in agent.mcp_servers:
            url = str(server.get("url") or "")
            if server.get("auth_mode") == "oauth2" and not url.lower().startswith("builtin"):
                if normalize_mcp_url(url) == key:
                    return True
    return False


async def delete_connector(
    session: AsyncSession, connector_id: str, *, commit: bool = True,
) -> bool:
    """Delete an entry: users' enablement rows go, its pending confirmations
    become ``expired`` / ``connector_removed`` (the record of decided ones
    stays), and the tokens of its sign-in key go when no other entry and no
    admin agent uses that key. False for an unknown id."""
    row = await get_connector(session, connector_id)
    if row is None:
        return False
    key = sign_in_key_of(row)
    named = _named_agent(row.type, config_of(row))
    await session.execute(
        delete(ChatUserConnector).where(ChatUserConnector.connector_id == connector_id))
    await session.execute(
        update(ChatConfirmation)
        .where(ChatConfirmation.connector_id == connector_id,
               ChatConfirmation.status == "pending")
        .values(status="expired", outcome_code=REMOVED_OUTCOME,
                decided_at=datetime.now(timezone.utc)))
    await session.execute(delete(Connector).where(Connector.id == connector_id))
    session.expunge(row)
    if key and not await _sign_in_key_in_use(session, key):
        await session.execute(delete(McpOAuthToken).where(McpOAuthToken.server_key == key))
    await sync_share_tools(session, named)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return True


# ---------------------------------------------------------------------------
# Users' enablement
# ---------------------------------------------------------------------------
def _visible(advanced: bool) -> Any:
    """The entries a user may list and enable: switched on by the admin, of an
    audience the user's role allows."""
    clause = Connector.enabled == 1
    if not advanced:
        clause = clause & (Connector.audience == "everyone")
    return clause


async def user_enabled_ids(session: AsyncSession, principal: str) -> set[str]:
    """The ids of every entry ``principal`` enabled (also ones the admin has
    switched off since; the turn build filters)."""
    result = await session.execute(
        select(ChatUserConnector.connector_id).where(ChatUserConnector.principal == principal))
    return {connector_id for (connector_id,) in result.all()}


async def users_enabled_count(session: AsyncSession, connector_id: str) -> int:
    result = await session.execute(
        select(func.count()).select_from(ChatUserConnector)
        .where(ChatUserConnector.connector_id == connector_id))
    return int(result.scalar_one())


async def set_user_enabled(
    session: AsyncSession, principal: str, connector_id: str, enabled: bool, *,
    advanced: bool, commit: bool = True,
) -> bool:
    """Enable (``True``) or disable an entry for ``principal``; answers the
    state it leaves. Enabling: ``ConnectorNotFound`` for an entry the user
    may not see (unknown, switched off, or advanced for a basic user);
    ``EnableLimit`` past :data:`MAX_ENABLED` enablement rows of the user,
    every row counted (also one of an entry no longer offered: else switching
    entries off and on would let a user hold more). Disabling always removes
    the user's own row, also of an entry no longer offered (the web chat lists
    it as ``unavailable``); ``ConnectorNotFound`` only when there is no row and
    the entry is not one the user may see.

    Enabling serialises per user: on SQLite ``begin_exclusive_write``, on
    Postgres and HANA the user's existing enablement rows ``FOR UPDATE``, so
    two enables at the limit take turns. A user with no row at all locks
    nothing; at most :data:`MAX_ENABLED` simultaneous first enables could
    pass together (accepted: each adds one row).
    """
    if not enabled:
        removed = await session.execute(
            delete(ChatUserConnector).where(ChatUserConnector.principal == principal,
                                            ChatUserConnector.connector_id == connector_id))
        if not removed.rowcount:
            visible = await session.execute(
                select(Connector.id).where(Connector.id == connector_id, _visible(advanced)))
            if visible.scalar_one_or_none() is None:
                await session.rollback()
                raise ConnectorNotFound(NOT_FOUND)
        if commit:
            await session.commit()
        return False
    await begin_exclusive_write(session)
    visible = await session.execute(
        select(Connector.id).where(Connector.id == connector_id, _visible(advanced)))
    if visible.scalar_one_or_none() is None:
        raise ConnectorNotFound(NOT_FOUND)
    mine = select(ChatUserConnector.connector_id).where(ChatUserConnector.principal == principal)
    if has_row_locks(session):
        mine = mine.with_for_update()
    held = {connector_id_ for (connector_id_,) in (await session.execute(mine)).all()}
    if connector_id not in held:
        if len(held) >= MAX_ENABLED:
            await session.rollback()
            raise EnableLimit(ENABLE_LIMIT_TEXT)
        await _begin_before_savepoint(session)
        try:
            async with session.begin_nested():
                session.add(ChatUserConnector(principal=principal, connector_id=connector_id))
                await session.flush()
        except IntegrityError:
            pass  # enabled meanwhile by the same user: the state asked for
    if commit:
        await session.commit()
    return True


# ---------------------------------------------------------------------------
# The share_tools mirror and the reach rule
# ---------------------------------------------------------------------------
async def _offered_agents(session: AsyncSession) -> dict[str, list[Connector]]:
    """Agent name -> the enabled ``agent_tools`` entries naming it."""
    result = await session.execute(
        select(Connector).where(Connector.type == "agent_tools", Connector.enabled == 1)
        .order_by(Connector.slug))
    offered: dict[str, list[Connector]] = {}
    for row in result.scalars():
        agent = config_of(row).get("agent")
        if isinstance(agent, str):
            offered.setdefault(agent, []).append(row)
    return offered


async def sync_share_tools(session: AsyncSession, names: set[str] | None = None) -> None:
    """Make ``agent_configs.share_tools`` 1 exactly while an enabled
    ``agent_tools`` entry names the agent, for the agents ``names`` (every
    agent when None: the migration's and a repair's call). The registry and
    the older code read the column; after the migration it is derived.

    The connector writes pass only the agents they touch, so before the
    migration ran an agent that shares the old way keeps its column.
    No commit."""
    if names is not None and not names:
        return
    offered = await _offered_agents(session)
    query = select(AgentConfig.id, AgentConfig.name, AgentConfig.share_tools)
    if names is not None:
        query = query.where(AgentConfig.name.in_(sorted(names)))
    flips: dict[int, list[int]] = {0: [], 1: []}
    for agent_id, name, share in (await session.execute(query)).all():
        wanted = 1 if name in offered else 0
        if (share or 0) != wanted:
            flips[wanted].append(agent_id)
    for value, ids in flips.items():
        for start in range(0, len(ids), _CHUNK):
            await session.execute(
                update(AgentConfig).where(AgentConfig.id.in_(ids[start:start + _CHUNK]))
                .values(share_tools=value))


async def check_connector_reach(
    session: AsyncSession,
    *,
    name: str,
    servers: list[dict[str, Any]],
    tier: Any,
    stored_name: str | None = None,
) -> None:
    """Refuse an agent write that would put a never-connector or a sending
    entry into an agent an enabled ``agent_tools`` entry offers, or make such
    an agent advanced while the entry is offered to everyone.

    ``ValueError`` with ``mcp_servers: this agent's tools are offered as
    connector "<slug>": <rule>`` (the slug is admin data, never input) or the
    ``tier:`` text. Called next to ``check_hana_reach`` by every write of an
    agent (``agents.db.upsert_agent`` and the admin update route) on the
    prepared server list and the tier the row will hold; ``stored_name`` is
    the name the row has before a rename. The turn build refuses the same
    entries again for rows no gate has seen.
    """
    own = {name, stored_name or name}
    offered = await _offered_agents(session)
    for agent_name in sorted(own):
        for row in offered.get(agent_name, []):
            problem = cc.agent_tools_problem(servers)
            if problem:
                raise ValueError(
                    f'mcp_servers: this agent\'s tools are offered as connector '
                    f'"{row.slug}": {problem}')
            if tier == "advanced" and row.audience == "everyone":
                raise ValueError(
                    f'tier: this agent\'s tools are offered as connector "{row.slug}" to '
                    "everyone; set the connector's audience to advanced first")


__all__ = [
    "ENABLE_LIMIT_TEXT", "FIXED_FIELDS", "MAX_ENABLED", "NOT_FOUND", "REMOVED_OUTCOME",
    "SLUG_TAKEN", "STALE_TEXT", "ConnectorConflict", "ConnectorNotFound", "EnableLimit",
    "check_connector_reach", "config_of", "create_connector", "delete_connector",
    "get_connector", "get_connector_by_slug", "list_connectors", "secret_of",
    "set_user_enabled", "sign_in_key_of", "sync_share_tools", "to_dict", "to_export",
    "update_connector", "user_enabled_ids", "users_enabled_count",
]
