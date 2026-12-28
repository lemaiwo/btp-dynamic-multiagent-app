"""Which agents may refresh a saved dashboard (design 2026-12-27, local).

A refresh runs unattended: nobody watches it and nobody confirms anything,
so it may only READ. An agent is refused when it can write, send or approve
(the never-connector rule of ``agents/connectors/config.py``, read through
the same constants: an approving ``builtin:bitbucket`` entry, ``builtin:odata``
with ``allow_write``, a sending built-in with ``allow_send``, any other write
switch of ``WRITE_SWITCHES``) or starts background runs (``builtin:reconcile``,
which keeps working after the turn that started it). ``builtin:hana`` and
``builtin:ariba`` are read-only and allowed; so are remote MCP servers (an
accepted risk of the design: their tools are not known here).

The rule covers what the agent can reach, as the channel rule does
(``channel_rules.reachable``): an admin agent AND every agent it can
delegate to through ``peers``, up to the registry's delegation bound,
enabled or not (towards refusing); a personal agent through every admin
agent it consults and their peers. A consult whose row is missing is
skipped: an agent that does not exist cannot write (the run builds no
delegation tool for it). The orchestrator delegates to every chat agent and
is never allowed. A personal agent needs at least one consult that is
chat-usable now (:data:`NO_CONSULT`): in a refresh it has no tool of its own
(no connectors, the document tools refuse), so its consults are its only
way to data.

:func:`build_problem` applies the same rule to the configuration the LOADED
registry build was made from (``BuildResult.configs``): the run uses that
build's tools, which lag the rows when a reload failed or was not made.

The write rule mirrors ``agents.connectors.config.agent_tools_problem`` (the
never-connector rule) through its own constants; a test holds the two
together.

It fails closed on configuration it cannot read: ``AgentConfig.mcp_servers``,
``peers`` and the personal agent's ``load_list`` swallow a stored value that
does not parse (a write switch in a broken ``oauth_json`` would read as no
switch at all), so the RAW columns are checked first (:func:`_raw_problem`):
not empty and not of the expected shape is a refusal.

Every answer is one fixed text (no agent name, no URL): the routes show it
after ``This agent cannot refresh dashboards: ``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agents.bitbucket_config import asks_to_approve
from agents.connectors.config import (
    APPROVING_URL,
    SENDING_URLS,
    WRITE_SWITCHES,
    WRITING_URL,
    switch_on,
    url_of,
)
from agents.db import AgentConfig
from agents.webchat.channel_rules import MAX_PEER_DEPTH
from agents.webchat.channel_rules import reachable as reachable_agents
from agents.webchat.user_agents import RefTarget, chat_usable, consult_names

__all__ = ["MAX_PEER_DEPTH", "agent_problem", "build_problem", "refresh_problem"]

RECONCILE_URL = "builtin:reconcile"

WRITES = "it can write, send or approve"
BACKGROUND = "it starts background runs"
UNREADABLE = "it has a configuration that cannot be read"
ORCHESTRATOR = "it is the orchestrator"
GONE = "it is no longer available"
NO_CONSULT = "it consults no agent that is available"
_DELEGATES = "an agent it delegates to "
_CONSULTS = "an agent it consults "


def _entry_problem(server: dict[str, Any]) -> str | None:
    # Mirrors the write part of agent_tools_problem (connectors/config.py).
    url = url_of(server)
    oauth = server.get("oauth")
    if url == APPROVING_URL and asks_to_approve(oauth):
        return WRITES
    if url == WRITING_URL and switch_on(oauth, "allow_write"):
        return WRITES
    if url in SENDING_URLS and switch_on(oauth, "allow_send"):
        return WRITES
    if any(switch_on(oauth, key) for key in WRITE_SWITCHES.get(url, ())):
        return WRITES
    if url == RECONCILE_URL:
        return BACKGROUND
    return None


def refresh_problem(servers: Any) -> str | None:
    """Why an agent holding ``servers`` (its ``mcp_servers``) may not refresh
    a dashboard, as a fixed rule text, or None. Any spelling of a URL; a
    switch counts unless it is ``false`` or absent."""
    for server in servers if isinstance(servers, list) else []:
        if isinstance(server, dict):
            problem = _entry_problem(server)
            if problem is not None:
                return problem
    return None


def _parsed(raw: str | None, shape: Callable[[Any], bool]) -> bool:
    """A stored JSON column is readable: NULL / empty, or JSON of ``shape``."""
    if raw is None or raw == "":
        return True
    try:
        return shape(json.loads(raw))
    except (TypeError, ValueError, RecursionError):
        return False


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _extras(value: Any) -> bool:
    """A list of entries each with a non-empty text ``url`` and, when it has
    one, an object ``oauth`` (``mcp_servers`` drops anything else)."""
    return isinstance(value, list) and all(
        isinstance(e, dict) and isinstance(e.get("url"), str) and e["url"].strip()
        and ("oauth" not in e or isinstance(e["oauth"], dict)) for e in value)


def _raw_problem(row: AgentConfig) -> str | None:
    if not (_parsed(row.oauth_json, lambda v: isinstance(v, dict))
            and _parsed(row.extra_servers_json, _extras)
            and _parsed(row.peers_json, _strings)):
        return UNREADABLE
    return None


def _through(prefix: str, rule: str) -> str:
    """``it can write ...`` said of a reached agent: ``<prefix>can write ...``."""
    return prefix + rule.removeprefix("it ")


async def _admin_problem(db: AsyncSession, row: AgentConfig, prefix: str | None) -> str | None:
    """The rule of ``row`` itself (``prefix`` None: said as ``it``), then of
    every agent it can delegate to (said with ``prefix`` or as delegated)."""
    for index, reached in enumerate(await reachable_agents(db, row)):
        rule = _raw_problem(reached) or refresh_problem(reached.mcp_servers)
        if rule is None:
            continue
        if prefix is not None:
            return _through(prefix, rule)
        return rule if index == 0 else _through(_DELEGATES, rule)
    return None


async def agent_problem(db: AsyncSession, target: RefTarget) -> str | None:
    """Why the agent a dashboard names (a resolved ``agent_ref``) may not
    refresh it, as a fixed rule text, or None."""
    if target.kind == "orchestrator":
        return ORCHESTRATOR
    if target.kind == "admin" and target.admin_row is not None:
        return await _admin_problem(db, target.admin_row, None)
    if target.kind == "mine" and target.user_row is not None:
        if not _parsed(target.user_row.consults_json, _strings):
            return UNREADABLE
        names = consult_names(target.user_row)
        if not names:
            return NO_CONSULT
        rows = {r.name: r for r in (await db.execute(
            select(AgentConfig).where(AgentConfig.name.in_(sorted(set(names)))))).scalars()}
        for name in names:
            row = rows.get(name)
            if row is not None:
                problem = await _admin_problem(db, row, _CONSULTS)
                if problem is not None:
                    return problem
        if not any(chat_usable(row) for row in rows.values()):
            return NO_CONSULT
        return None
    return GONE


def _reached_configs(by_name: dict[Any, dict[str, Any]], start: str) -> list[dict[str, Any]]:
    """The build's configuration of ``start`` and of every agent it reaches
    through ``peers`` there, level by level up to :data:`MAX_PEER_DEPTH`."""
    seen, found, level = {start}, [], [start]
    for depth in range(MAX_PEER_DEPTH + 1):
        configs = [by_name[n] for n in level if n in by_name]
        found.extend(configs)
        if depth == MAX_PEER_DEPTH:
            break
        names = sorted({p for c in configs for p in (c.get("peers") or [])
                        if isinstance(p, str)} - seen)
        seen.update(names)
        level = names
    return found


def build_problem(configs: Any, target: RefTarget) -> str | None:
    """:func:`agent_problem` over ``configs``, the configuration the loaded
    registry build was made from (``BuildResult.configs``: ``to_dict()`` of
    each row, the ``oauth`` switches kept), for the agents the run of
    ``target`` reaches through that build. A name the build holds no
    configuration for builds no tool and is skipped; the admin target itself
    must be there. A ``configs`` that is no list (a stand-in build) judges
    nothing."""
    if not isinstance(configs, list):
        return None
    by_name = {c.get("name"): c for c in configs if isinstance(c, dict)}
    if target.kind == "admin":
        if target.name not in by_name:
            return GONE
        starts, prefix = [target.name], None
    elif target.kind == "mine" and target.user_row is not None:
        starts, prefix = consult_names(target.user_row), _CONSULTS
    else:
        return ORCHESTRATOR if target.kind == "orchestrator" else GONE
    for start in starts:
        for index, cfg in enumerate(_reached_configs(by_name, start)):
            rule = refresh_problem(cfg.get("mcp_servers"))
            if rule is None:
                continue
            if prefix is not None:
                return _through(prefix, rule)
            return rule if index == 0 else _through(_DELEGATES, rule)
    return None
