"""The ``connectors`` section of a configuration bundle (``/admin/api/export``
and ``/admin/api/import``).

**Export** carries every entry by slug (`store.to_export`): never the secret,
``has_secret`` instead, so the importing side knows one is needed.

**Import** (`import_connectors`, called by ``agents.admin.api_import`` after
the agents of the bundle, in its one transaction, without committing) takes
entries by slug, at most :data:`MAX_IMPORT_CONNECTORS`:

* an entry goes through the store as a whole (``create_connector`` /
  ``update_connector``, the same reading as the admin routes), and a refusal is
  one line naming the entry (by slug when it has the form of one, else by
  position) and the field, never a value;
* ``has_secret`` is dropped; a ``secret`` object in a hand-written bundle is
  taken like the admin route takes one;
* an entry that needs a secret and has none (a new one, or an existing one
  without a stored secret) is stored ``enabled: false`` with a warning, so a
  bundle moved to another landscape does not fail on the secrets an export
  never carries;
* an entry the bundle carries unchanged is not written (its ``updated_at``
  stays, so an open admin tab does not answer 409);
* ``replace`` deletes the entries the bundle does not carry, only when it
  carries a non-empty section (the OData rule), each by `store.delete_connector`
  (users' enablement goes with it), and says which went.

**An old bundle** (`offer_old_sharers`): an agent the bundle carries with
``share_tools`` the JSON boolean ``true`` and no ``agent_tools`` entry naming
it gets one by the migration's rules (``agents.connectors.migration``):
audience its tier, switched off with a warning when it holds what an offered
agent may not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agents.connectors import config as cc
from agents.connectors import migration
from agents.connectors import store as cs
from agents.connectors.types import get_type

MAX_IMPORT_CONNECTORS = 100
_SLUG_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")
_ENTRY_KEYS = ("slug", "type", "name", "description", "enabled", "audience", "config", "secret")


@dataclass
class ConnectorImport:
    carried: bool = False
    # Every slug the bundle names (stored or refused: a refused entry is not
    # an absent one, so replace must not remove it).
    named: set[str] = field(default_factory=set)
    created: int = 0
    updated: int = 0
    removed: list[str] = field(default_factory=list)
    # The entries whose write touched the share_tools mirror.
    agent_tools_changed: bool = False


async def export_connectors(session: AsyncSession) -> list[dict[str, Any]]:
    return [cs.to_export(row) for row in await cs.list_connectors(session)]


def _section(section: Any, errors: list[str]) -> list[Any] | None:
    if section is None:
        return None
    if not isinstance(section, list):
        errors.append("connectors: expected a list of connectors")
        return None
    if len(section) > MAX_IMPORT_CONNECTORS:
        errors.append(f"connectors: more than {MAX_IMPORT_CONNECTORS} connectors in one bundle")
        return None
    return section or None


def _label(entry: Any, position: int) -> str:
    slug = entry.get("slug") if isinstance(entry, dict) else None
    if isinstance(slug, str) and _SLUG_RE.fullmatch(slug):
        return f"Connector '{slug}'"
    return f"Connector #{position}"


def _needs_secret(entry: dict[str, Any]) -> bool:
    try:
        kind = get_type(entry.get("type"))
        return kind.needs_secret(kind.check_config(entry.get("config")))
    except cc.ConnectorConfigError:
        return False  # the store's own refusal names it


def _unchanged(row: Any, entry: dict[str, Any]) -> bool:
    if "secret" in entry and entry["secret"] is not None:
        return False
    stored = cs.to_export(row)
    stored.pop("has_secret")
    try:
        config = get_type(row.type).check_config(entry.get("config"))
    except cc.ConnectorConfigError:
        return False
    wanted = {key: entry.get(key) for key in stored if key != "config"}
    return {**wanted, "config": config} == stored


async def import_connectors(
    session: AsyncSession, section: Any, *, replace: bool, principal: str | None,
    errors: list[str], warnings: list[str],
) -> ConnectorImport:
    """Upsert a bundle's connectors by slug, without committing (see the
    module docstring). ``api_import`` made the transaction a writer at its
    first statement (SQLite) and the entries are read ``FOR UPDATE`` by each
    update (Postgres, HANA): an update asks for no write lock of its own."""
    result = ConnectorImport()
    entries = _section(section, errors)
    if entries is None:
        return result
    result.carried = True
    existing = {row.slug: row for row in await cs.list_connectors(session)}
    seen: set[str] = set()
    for position, raw in enumerate(entries, start=1):
        label = _label(raw, position)
        if not isinstance(raw, dict):
            errors.append(f"{label}: body: must be an object")
            continue
        slug = raw.get("slug")
        if isinstance(slug, str) and _SLUG_RE.fullmatch(slug):
            result.named.add(slug)
            if slug in seen:
                errors.append(f"{label}: listed more than once")
                continue
            seen.add(slug)
        entry = {key: value for key, value in raw.items() if key != "has_secret"}
        if set(entry) - set(_ENTRY_KEYS):
            errors.append(f"{label}: body: holds a key a connector does not have")
            continue
        row = existing.get(slug) if isinstance(slug, str) else None
        has_secret = (entry.get("secret") is not None) or bool(row is not None and row.has_secret)
        if entry.get("enabled") is True and not has_secret and _needs_secret(entry):
            entry["enabled"] = False
            warnings.append(f"{label}: stored switched off: it needs a client secret, which "
                            "a bundle does not carry; enter it in the admin UI")
        try:
            if row is None:
                await cs.create_connector(session, entry, principal=principal, commit=False)
                result.created += 1
            elif _unchanged(row, entry):
                continue
            else:
                if row.type != entry.get("type"):
                    raise cs.ConnectorConflict(cs.FIXED_FIELDS)
                body = {key: value for key, value in entry.items()
                        if key not in ("slug", "type")}
                await cs.update_connector(session, row.id, body, principal=principal,
                                          commit=False, write_locked=True)
                result.updated += 1
        except (cc.ConnectorConfigError, cs.ConnectorConflict) as exc:
            errors.append(f"{label}: {exc}")
            continue
        except cs.ConnectorStoreError:
            # The store's fixed text only: the database error never leaves it.
            errors.append(f"{label}: {cs.SECRET_NOT_STORED}")
            continue
        if entry.get("type") == "agent_tools":
            result.agent_tools_changed = True
    if replace:
        for slug, row in sorted(existing.items()):
            if slug in result.named:
                continue
            if row.type == "agent_tools":
                result.agent_tools_changed = True
            await cs.delete_connector(session, row.id, commit=False)
            result.removed.append(slug)
        if result.removed:
            names = ", ".join(f"'{slug}'" for slug in result.removed)
            warnings.append(f"Connector(s) removed by replace: {names}")
    return result


async def offer_old_sharers(
    session: AsyncSession, names: list[str], *, principal: str | None, warnings: list[str],
) -> list[str]:
    """Offer each agent of ``names`` (the bundle's agents with ``share_tools``
    true) that no ``agent_tools`` entry names yet, by the migration's rules;
    answers the slugs made. No commit."""
    from agents.db import get_agent_by_name

    named = await migration.named_agents(session)
    taken = {row.slug for row in await cs.list_connectors(session)}
    made: list[str] = []
    for name in names:
        if name in named:
            continue
        agent = await get_agent_by_name(session, name)
        if agent is None:
            continue
        try:
            row, problem = await migration.offer_agent(session, agent, taken, principal=principal)
        except (cc.ConnectorConfigError, cs.ConnectorConflict) as exc:
            warnings.append(f"Agent '{name}': shared its tools, but cannot be offered as a "
                            f"connector: {exc}")
            continue
        named[name] = row.slug
        made.append(row.slug)
        if problem:
            warnings.append(f"Agent '{name}': shared its tools; offered as connector "
                            f"\"{row.slug}\", switched off: {problem}")
        else:
            warnings.append(f"Agent '{name}': shared its tools; now offered as connector "
                            f"\"{row.slug}\"")
    return made


__all__ = ["MAX_IMPORT_CONNECTORS", "ConnectorImport", "export_connectors",
           "import_connectors", "offer_old_sharers"]
