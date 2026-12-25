"""The one-time move of ``share_tools`` into the connector catalogue (2.66.0).

Before the connector library an admin agent lent its tools to personal agents
with the ``share_tools`` switch, and a personal agent named such agents in
``chat_user_agents.tools_json``. :func:`migrate_once` turns that into
catalogue rows, once per database (``orchestrator_config.connectors_migrated_at``):

* every agent with ``share_tools`` becomes an ``agent_tools`` entry named like
  the agent, audience = the agent's tier. The entry is **enabled** unless the
  agent holds what an offered agent may not (`config.agent_tools_problem`: a
  never-connector or a sending entry, the owner's decision of 2026-12-23);
  then it is stored **disabled** with one WARNING naming the agent and the
  fixed rule, and those users lose the tools;
* every user whose personal agents named an agent that became an enabled
  entry gets an enablement row for it (at most ``store.MAX_ENABLED``), and
  each such personal agent gets ``connectors_json``: the ids of those
  entries, so it keeps exactly the tools it had (``[]`` when none of them
  survived: it had tools and must not get every connector instead);
* ``share_tools`` of every agent is derived from then on
  (`store.sync_share_tools`).

An agent an ``agent_tools`` entry already names is left alone. A second
start changes nothing, so an entry the admin deletes afterwards is never made
again. :func:`plan_migration` is the read-only half, which
``scripts/connectors_migration_dry_run.py`` prints for the owner before a
deploy: it reads columns by name and works on a 2.65.0 registry too (no
connectors table, no marker column), and both halves take their decision
from :func:`decide`. :func:`migrate_once` never raises (a failure is rolled
back, logged by class, and tried again at the next start, with
``share_tools`` untouched).
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agents.connectors import config as cc
from agents.connectors import store as cs
from agents.text_units import cut_utf16

logger = logging.getLogger(__name__)

PRINCIPAL = "connectors-migration"
_SLUG_MAX = 24


@dataclass
class PlannedEntry:
    """What one sharing agent becomes. ``existing``: the slug of an entry that
    names the agent already (nothing is made). ``refused``: why no entry can
    be stored at all (the agent's name or tier does not fit an entry)."""

    agent: str
    slug: str
    audience: str
    problem: str | None = None
    existing: str | None = None
    refused: str | None = None
    personal_agents: int = 0
    users: int = 0

    @property
    def enabled(self) -> bool:
        return self.problem is None and self.existing is None and self.refused is None


@dataclass
class ExistingEntry:
    """An ``agent_tools`` entry of a database (``agent`` None when its
    configuration does not read)."""

    slug: str
    agent: str | None
    audience: str
    enabled: bool


@dataclass
class MigrationPlan:
    migrated_at: datetime | None
    entries: list[PlannedEntry] = field(default_factory=list)
    # Personal agents (and their users) whose tools name an agent that is no
    # longer sharing: those names were dropped by the web chat already.
    stale_personal_agents: int = 0
    stale_users: int = 0
    # Personal agents (and their users) without a tool list of their own:
    # after the migration they use every connector their user enables.
    without_tool_list: int = 0
    without_tool_list_users: int = 0
    # A migrated database: the agent_tools entries there are.
    existing_entries: list[ExistingEntry] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pure helpers (shared with the bundle import of an old bundle)
# ---------------------------------------------------------------------------
def slug_for(name: str, taken: set[str]) -> str:
    """A free slug of ``^[a-z][a-z0-9_]{0,23}$`` made from an agent name."""
    base = re.sub(r"[^a-z0-9_]+", "_", name.lower())
    base = re.sub(r"_+", "_", base).strip("_")
    if not base or not base[0].isalpha():
        base = f"a_{base}".rstrip("_")
    base = base[:_SLUG_MAX].rstrip("_")
    candidate, n = base, 2
    while candidate in taken:
        suffix = f"_{n}"
        candidate = base[:_SLUG_MAX - len(suffix)].rstrip("_") + suffix
        n += 1
    return candidate


def description_for(text: str | None) -> str:
    """An agent's description as an entry may hold it: without control or
    format characters but line feeds and tabs, at most 500 UTF-16 units."""
    kept = "".join(
        ch for ch in (text or "")
        if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp")
    )
    return cut_utf16(kept.strip(), cc.DESCRIPTION_MAX).strip()


def _tier_of(agent: Any) -> str:
    return "advanced" if (agent.tier or "basic") == "advanced" else "everyone"


def entry_for(agent: Any, slug: str) -> tuple[dict[str, Any], str | None]:
    """The create body of the ``agent_tools`` entry offering ``agent``, and the
    rule that keeps it disabled (None: enabled)."""
    problem = cc.agent_tools_problem(agent.mcp_servers)
    return {
        "slug": slug, "type": "agent_tools", "name": agent.name,
        "description": description_for(agent.description),
        "enabled": problem is None, "audience": _tier_of(agent),
        "config": {"agent": agent.name},
    }, problem


def check_body(body: dict[str, Any]) -> None:
    """The field checks a create of ``body`` would make, without a database:
    ``ConnectorConfigError`` with the store's text (the dry run's "not
    offered" reason)."""
    from agents.connectors.types import get_type

    cc.check_slug(body["slug"])
    cc.check_name(body["name"])
    cc.check_description(body["description"])
    get_type(body["type"]).check_config(body["config"])


async def named_agents(session: AsyncSession) -> dict[str, str]:
    """Agent name -> the slug of the first ``agent_tools`` entry naming it,
    enabled or not."""
    named: dict[str, str] = {}
    for row in await cs.list_connectors(session):
        agent = cs.config_of(row).get("agent") if row.type == "agent_tools" else None
        if isinstance(agent, str):
            named.setdefault(agent, row.slug)
    return named


async def offer_agent(
    session: AsyncSession, agent: Any, taken: set[str], *, principal: str,
) -> tuple[Any, str | None]:
    """Store the ``agent_tools`` entry offering ``agent`` (no commit) and
    answer ``(row, problem)``; ``ConnectorConfigError`` when the agent cannot
    be offered at all (a name an entry cannot hold)."""
    slug = slug_for(agent.name, taken)
    body, problem = entry_for(agent, slug)
    row = await cs.create_connector(session, body, principal=principal, commit=False)
    taken.add(slug)
    return row, problem


# ---------------------------------------------------------------------------
# The decision (shared by the plan and the migration)
# ---------------------------------------------------------------------------
def decide(
    agents: list[Any], named: dict[str, str], taken: set[str],
) -> list[tuple[Any, PlannedEntry, dict[str, Any] | None]]:
    """For each sharing agent (by name): what it becomes, and the create body
    of its entry (None when an entry names it already). ``taken`` grows by
    every slug handed out. The one decision of :func:`plan_migration` and
    :func:`migrate_once`, so the dry run cannot list what the start does
    not do."""
    out: list[tuple[Any, PlannedEntry, dict[str, Any] | None]] = []
    for agent in agents:
        if agent.name in named:
            out.append((agent, PlannedEntry(agent.name, named[agent.name], _tier_of(agent),
                                            existing=named[agent.name]), None))
            continue
        slug = slug_for(agent.name, taken)
        body, problem = entry_for(agent, slug)
        refused = None
        try:
            check_body(body)
        except cc.ConnectorConfigError as exc:
            refused = str(exc)
        if refused is None:
            taken.add(slug)
        out.append((agent, PlannedEntry(agent.name, slug, body["audience"], problem=problem,
                                        refused=refused), body))
    return out


def _names_in(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(v for v in value if isinstance(v, str)))


# ---------------------------------------------------------------------------
# Plan (read only): columns by name, so it reads a 2.65.0 registry as well
# ---------------------------------------------------------------------------
# What a sharing agent's decision reads (`entry_for`, `AgentConfig.mcp_servers`):
# all of these exist since long before 2.66.0.
_AGENT_COLUMNS = ("name", "description", "tier", "mcp_url", "auth_mode", "oauth_json",
                  "extra_servers_json")


# The schema the connection's unqualified names resolve to on SAP HANA: in an
# HDI registry that is the container's schema.
CURRENT_SCHEMA = text("SELECT CURRENT_SCHEMA FROM DUMMY")


class PlanFailed(Exception):
    """A step of :func:`plan_migration` failed. Carries the fixed name of the
    step and the class name of the error, never its text (a driver's text can
    name tables, schemas, users and hosts); the error itself is the cause."""

    def __init__(self, step: str, error_class: str) -> None:
        super().__init__(f"{step} ({error_class})")
        self.step = step
        self.error_class = error_class


@contextmanager
def _step(name: str) -> Iterator[None]:
    try:
        yield
    except PlanFailed:
        raise
    except Exception as exc:
        raise PlanFailed(name, type(exc).__name__) from exc


def _current_schema(sync_conn: Any) -> str | None:
    """The schema to inspect: on SAP HANA the connection's CURRENT_SCHEMA,
    because sqlalchemy-hana's inspector looks in ``CURRENT_USER``'s schema
    when it is given none, and an HDI registry's tables live in the
    container's schema, not the runtime user's. ``None`` on every other
    dialect (Postgres resolves an unqualified name through ``search_path``,
    which is ``PG_SCHEMA`` alone when that is set; SQLite has one schema)."""
    if sync_conn.dialect.name != "hana":
        return None
    raw = sync_conn.execute(CURRENT_SCHEMA).scalar()
    if not isinstance(raw, str) or not raw:
        return None
    # The inspector denormalises what it is given, as it does its own default.
    return sync_conn.dialect.normalize_name(raw)


async def _schema(session: AsyncSession) -> tuple[bool, bool]:
    """``(connectors table, migration marker column)`` of this database: a
    registry of 2.65.0 has neither. Read through the dialect's inspector, in
    the schema the app's own unqualified statements use."""
    conn = await session.connection()

    def look(sync_conn: Any) -> tuple[bool, bool]:
        schema = _current_schema(sync_conn)
        found = inspect(sync_conn)
        columns = {str(c["name"]).lower()
                   for c in found.get_columns("orchestrator_config", schema=schema)}
        return found.has_table("connectors", schema=schema), "connectors_migrated_at" in columns

    return await conn.run_sync(look)


async def _sharing_agents(session: AsyncSession) -> list[Any]:
    """The sharing agents as transient ``AgentConfig`` objects holding only
    :data:`_AGENT_COLUMNS` (never added to a session)."""
    from agents.db import AgentConfig

    columns = [getattr(AgentConfig, name) for name in _AGENT_COLUMNS]
    rows = await session.execute(
        select(*columns).where(AgentConfig.share_tools == 1).order_by(AgentConfig.name))
    return [AgentConfig(**dict(zip(_AGENT_COLUMNS, row, strict=True))) for row in rows.all()]


async def _entries(session: AsyncSession) -> list[ExistingEntry]:
    """The ``agent_tools`` entries there are, by slug (columns by name)."""
    from agents.db import Connector

    rows = await session.execute(
        select(Connector.slug, Connector.config_json, Connector.enabled, Connector.audience)
        .where(Connector.type == "agent_tools").order_by(Connector.slug))
    out: list[ExistingEntry] = []
    for slug, raw, enabled, audience in rows.all():
        try:
            agent = json.loads(raw or "{}").get("agent")
        except (ValueError, AttributeError):
            agent = None
        out.append(ExistingEntry(slug, agent if isinstance(agent, str) else None,
                                 audience, bool(enabled)))
    return out


async def plan_migration(session: AsyncSession) -> MigrationPlan:
    """What :func:`migrate_once` would do now. Writes nothing. Works on a
    registry of 2.65.0 (no connectors table, no marker column: not migrated
    yet, no entry) and of 2.66.0; on a migrated one it answers the entries
    there are instead. A failure is :class:`PlanFailed`, naming the step."""
    from agents.db import ChatUserAgent, Connector, OrchestratorConfig

    with _step("while reading the schema"):
        has_connectors, has_marker = await _schema(session)
    migrated_at = None
    if has_marker:
        with _step("while reading the migration marker"):
            migrated_at = (await session.execute(
                select(OrchestratorConfig.connectors_migrated_at)
                .where(OrchestratorConfig.id == 1))).scalar_one_or_none()
    plan = MigrationPlan(migrated_at=migrated_at)
    if migrated_at is not None:
        with _step("while reading the connectors"):
            plan.existing_entries = await _entries(session) if has_connectors else []
        with _step("while reading the personal agents"):
            rows = await session.execute(select(ChatUserAgent.principal)
                                         .where(ChatUserAgent.connectors_json.is_(None)))
            principals = [principal for (principal,) in rows.all()]
        _count_without_list(plan, principals)
        return plan
    with _step("while reading the connectors"):
        existing = await _entries(session) if has_connectors else []
        taken = set()
        if has_connectors:
            taken = {slug for (slug,) in (await session.execute(select(Connector.slug))).all()}
    named: dict[str, str] = {}
    for entry in existing:
        if entry.agent is not None:
            named.setdefault(entry.agent, entry.slug)
    with _step("while reading the sharing agents"):
        sharing = await _sharing_agents(session)
    for _agent, planned, _body in decide(sharing, named, taken):
        plan.entries.append(planned)
    by_agent = {entry.agent: entry for entry in plan.entries}
    users: dict[str, set[str]] = {}
    stale: set[str] = set()
    without: list[str] = []
    with _step("while reading the personal agents"):
        personal = (await session.execute(
            select(ChatUserAgent.principal, ChatUserAgent.tools_json))).all()
    for principal, raw in personal:
        names = _names_in(raw)
        if not names:
            without.append(principal)
            continue
        for name in names:
            if name in by_agent:
                by_agent[name].personal_agents += 1
                users.setdefault(name, set()).add(principal)
        if any(name not in by_agent for name in names):
            plan.stale_personal_agents += 1
            stale.add(principal)
    for name, principals in users.items():
        by_agent[name].users = len(principals)
    plan.stale_users = len(stale)
    _count_without_list(plan, without)
    return plan


def _count_without_list(plan: MigrationPlan, principals: list[str]) -> None:
    plan.without_tool_list = len(principals)
    plan.without_tool_list_users = len(set(principals))


# ---------------------------------------------------------------------------
# Apply (the start, on the 2.66.0 schema)
# ---------------------------------------------------------------------------
async def _orchestrator(session: AsyncSession, *, lock: bool) -> Any:
    from agents.db import OrchestratorConfig, has_row_locks

    query = select(OrchestratorConfig).where(OrchestratorConfig.id == 1)
    if lock and has_row_locks(session):
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


async def _personal_tools(session: AsyncSession) -> list[tuple[Any, list[str]]]:
    """Every personal agent that names tool sources, with the names."""
    from agents.db import ChatUserAgent

    result = await session.execute(
        select(ChatUserAgent).where(ChatUserAgent.tools_json.is_not(None)))
    return [(row, names) for row in result.scalars() if (names := _names_in(row.tools_json))]


async def _apply(session: AsyncSession) -> dict[str, int]:
    from agents.db import AgentConfig, ChatUserConnector

    counts = {"enabled": 0, "disabled": 0, "kept": 0, "refused": 0,
              "personal_agents": 0, "enablements": 0}
    sharing = (await session.execute(
        select(AgentConfig).where(AgentConfig.share_tools == 1).order_by(AgentConfig.name)
    )).scalars().all()
    named = await named_agents(session)
    taken = {row.slug for row in await cs.list_connectors(session)}
    # Agent name -> the id of the ENABLED entry offering it.
    offered: dict[str, str] = {}
    for agent, planned, body in decide(list(sharing), named, taken):
        if planned.existing is not None:
            counts["kept"] += 1
            continue
        if planned.refused is not None or body is None:
            counts["refused"] += 1
            logger.warning("connectors migration: agent %s was not offered: %s",
                           agent.name, planned.refused)
            continue
        try:
            row = await cs.create_connector(session, body, principal=PRINCIPAL, commit=False)
        except (cc.ConnectorConfigError, cs.ConnectorConflict) as exc:
            counts["refused"] += 1
            logger.warning("connectors migration: agent %s was not offered: %s", agent.name, exc)
            continue
        if planned.problem:
            counts["disabled"] += 1
            logger.warning("connectors migration: agent %s is offered as connector %s, "
                           "switched off: %s", agent.name, row.slug, planned.problem)
        else:
            counts["enabled"] += 1
            offered[agent.name] = row.id
    for row in await cs.list_connectors(session):
        agent = cs.config_of(row).get("agent") if row.type == "agent_tools" else None
        if row.enabled and isinstance(agent, str):
            offered.setdefault(agent, row.id)
    per_user: dict[str, list[str]] = {}
    for personal, names in await _personal_tools(session):
        ids = list(dict.fromkeys(offered[name] for name in names if name in offered))
        personal.connectors_json = json.dumps(ids)
        counts["personal_agents"] += 1
        mine = per_user.setdefault(personal.principal, [])
        mine.extend(i for i in ids if i not in mine)
    for principal, ids in sorted(per_user.items()):
        held = await cs.user_enabled_ids(session, principal)
        room = cs.MAX_ENABLED - len(held)
        for connector_id in ids:
            if connector_id in held:
                continue
            if room <= 0:
                logger.warning("connectors migration: a user named more than %d tool "
                               "sources; the rest were not enabled", cs.MAX_ENABLED)
                break
            session.add(ChatUserConnector(principal=principal, connector_id=connector_id))
            held.add(connector_id)
            room -= 1
            counts["enablements"] += 1
    await session.flush()
    await cs.sync_share_tools(session, None)
    return counts


async def migrate_once(session_factory: Any = None) -> dict[str, int] | None:
    """Run the migration when this database has not had it; answers the
    counts, or None when it ran before, the settings row is missing or the
    migration failed (rolled back, one WARNING with the class; retried at the
    next start). Never raises."""
    from agents.db import SessionLocal, begin_exclusive_write

    factory = session_factory or SessionLocal
    try:
        async with factory() as session:
            await begin_exclusive_write(session)
            settings = await _orchestrator(session, lock=True)
            if settings is None or settings.connectors_migrated_at is not None:
                await session.rollback()
                return None
            counts = await _apply(session)
            settings.connectors_migrated_at = datetime.now(timezone.utc)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - a start must not fail on it
        logger.warning("connectors migration failed (%s); share_tools is unchanged and "
                       "the migration runs again at the next start", type(exc).__name__)
        return None
    logger.info("connectors migration: %d entries enabled, %d switched off, %d already "
                "offered, %d not offered; %d personal agents, %d enablements",
                counts["enabled"], counts["disabled"], counts["kept"], counts["refused"],
                counts["personal_agents"], counts["enablements"])
    return counts


__all__ = [
    "CURRENT_SCHEMA", "ExistingEntry", "MigrationPlan", "PlanFailed", "PlannedEntry", "decide",
    "description_for", "entry_for",
    "migrate_once", "named_agents", "offer_agent", "plan_migration", "slug_for",
]
