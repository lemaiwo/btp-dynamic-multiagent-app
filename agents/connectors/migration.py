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
deploy; :func:`migrate_once` never raises (a failure is rolled back, logged by
class, and tried again at the next start, with ``share_tools`` untouched).
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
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
class MigrationPlan:
    migrated_at: datetime | None
    entries: list[PlannedEntry] = field(default_factory=list)
    # Personal agents (and their users) whose tools name an agent that is no
    # longer sharing: those names were dropped by the web chat already.
    stale_personal_agents: int = 0
    stale_users: int = 0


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
# Plan (read only) and apply
# ---------------------------------------------------------------------------
async def _orchestrator(session: AsyncSession, *, lock: bool) -> Any:
    from agents.db import OrchestratorConfig, has_row_locks

    query = select(OrchestratorConfig).where(OrchestratorConfig.id == 1)
    if lock and has_row_locks(session):
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


def _names_in(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(v for v in value if isinstance(v, str)))


async def _personal_tools(session: AsyncSession) -> list[tuple[Any, list[str]]]:
    """Every personal agent that names tool sources, with the names."""
    from agents.db import ChatUserAgent

    result = await session.execute(
        select(ChatUserAgent).where(ChatUserAgent.tools_json.is_not(None)))
    return [(row, names) for row in result.scalars() if (names := _names_in(row.tools_json))]


async def plan_migration(session: AsyncSession) -> MigrationPlan:
    """What :func:`migrate_once` would do now. Writes nothing."""
    from agents.db import AgentConfig

    settings = await _orchestrator(session, lock=False)
    plan = MigrationPlan(migrated_at=None if settings is None else settings.connectors_migrated_at)
    sharing = (await session.execute(
        select(AgentConfig).where(AgentConfig.share_tools == 1).order_by(AgentConfig.name)
    )).scalars().all()
    named = await named_agents(session)
    taken = {row.slug for row in await cs.list_connectors(session)}
    for agent in sharing:
        if agent.name in named:
            plan.entries.append(PlannedEntry(
                agent.name, named[agent.name], _tier_of(agent), existing=named[agent.name]))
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
        plan.entries.append(PlannedEntry(
            agent.name, slug, body["audience"], problem=problem, refused=refused))
    by_agent = {entry.agent: entry for entry in plan.entries}
    users: dict[str, set[str]] = {}
    stale: set[str] = set()
    for personal, names in await _personal_tools(session):
        for name in names:
            if name in by_agent:
                by_agent[name].personal_agents += 1
                users.setdefault(name, set()).add(personal.principal)
        if any(name not in by_agent for name in names):
            plan.stale_personal_agents += 1
            stale.add(personal.principal)
    for name, principals in users.items():
        by_agent[name].users = len(principals)
    plan.stale_users = len(stale)
    return plan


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
    for agent in sharing:
        if agent.name in named:
            counts["kept"] += 1
            continue
        try:
            row, problem = await offer_agent(session, agent, taken, principal=PRINCIPAL)
        except (cc.ConnectorConfigError, cs.ConnectorConflict) as exc:
            counts["refused"] += 1
            logger.warning("connectors migration: agent %s was not offered: %s", agent.name, exc)
            continue
        if problem:
            counts["disabled"] += 1
            logger.warning("connectors migration: agent %s is offered as connector %s, "
                           "switched off: %s", agent.name, row.slug, problem)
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
    "MigrationPlan", "PlannedEntry", "description_for", "entry_for", "migrate_once",
    "named_agents", "offer_agent", "plan_migration", "slug_for",
]
