"""Admin agents as the ``agent_tools`` entries of the catalogue name them.

An ``agent_tools`` entry names an admin agent by NAME (``config.agent``), so
what happens to the agent reaches the entry:

* **rename** (`rename_agent_in_connectors`): every entry naming the old name,
  enabled or not, is pointed at the new one in the same transaction, and its
  ``updated_at`` moves (an admin tab open on the entry reloads it rather than
  saving the old name back);
* **delete** (`connectors_naming`): refused while any entry names the agent,
  enabled or not, as the admin route refuses a workflow step's agent: an
  entry is never changed or removed behind the admin's back, and deleting it
  would take users' enablement with it. ``?force=true`` does not change that;
* the agent answers of the admin API carry ``offered_as`` (`offered_as_map`):
  the slugs of the ENABLED entries naming it, the same rule as the derived
  ``share_tools``.

Statements as in ``store.py``: the configuration is ``Text`` and is read in
Python, never compared in SQL.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agents.connectors import store as cs
from agents.db import Connector, next_stamp


async def _agent_tools(session: AsyncSession, *, lock: bool = False) -> list[Connector]:
    query = select(Connector).where(Connector.type == "agent_tools").order_by(Connector.slug)
    if lock:
        from agents.db import has_row_locks

        if has_row_locks(session):
            query = query.with_for_update()
    return list((await session.execute(query)).scalars().all())


def _agent_of(row: Connector) -> str | None:
    agent = cs.config_of(row).get("agent")
    return agent if isinstance(agent, str) else None


async def offered_as_map(session: AsyncSession) -> dict[str, list[str]]:
    """Agent name -> the slugs of the enabled ``agent_tools`` entries naming it."""
    offered: dict[str, list[str]] = {}
    for row in await _agent_tools(session):
        agent = _agent_of(row)
        if row.enabled and agent is not None:
            offered.setdefault(agent, []).append(row.slug)
    return offered


async def connectors_naming(session: AsyncSession, name: str) -> list[str]:
    """The slugs of every ``agent_tools`` entry naming ``name``, enabled or not."""
    return [row.slug for row in await _agent_tools(session) if _agent_of(row) == name]


def naming_refusal(name: str, slugs: list[str]) -> str:
    """The 409 of a delete (or a replace import) of an agent an entry names.
    The slugs are admin data, never input."""
    listed = ", ".join(f'"{slug}"' for slug in slugs)
    return (f"Agent {name!r} is offered as connector(s) {listed}: delete those connectors "
            "or point them at another agent first.")


async def rename_agent_in_connectors(
    session: AsyncSession, old_name: str, new_name: str, *, principal: str | None = None,
) -> list[str]:
    """Point every entry naming ``old_name`` at ``new_name`` (no commit);
    answers their slugs. The caller renames the agent in the same
    transaction; the ``share_tools`` column moves with the row."""
    if old_name == new_name:
        return []
    changed: list[str] = []
    for row in await _agent_tools(session, lock=True):
        if _agent_of(row) != old_name:
            continue
        config: dict[str, Any] = {**cs.config_of(row), "agent": new_name}
        row.config_json = json.dumps(config)
        row.updated_at = next_stamp(row.updated_at)
        if principal is not None:
            row.updated_by = principal
        changed.append(row.slug)
    if changed:
        await session.flush()
    return changed


__all__ = ["connectors_naming", "naming_refusal", "offered_as_map",
           "rename_agent_in_connectors"]
