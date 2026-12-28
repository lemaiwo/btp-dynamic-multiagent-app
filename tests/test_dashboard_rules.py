"""Which agents may refresh a saved dashboard (``agents/webchat/dashboard_rules.py``):
a refresh runs unattended, so no agent that can write, send, approve or start
background runs, on itself or on an agent it delegates to or consults.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_dashboard_rules.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from sqlalchemy import delete

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()

from agents.db import AgentConfig, ChatUserAgent, SessionLocal, init_db  # noqa: E402
from agents.webchat import dashboard_rules as rules  # noqa: E402
from agents.webchat.user_agents import RefTarget  # noqa: E402

WRITES = "it can write, send or approve"
BACKGROUND = "it starts background runs"


def entry(url: str, **oauth) -> dict:
    out = {"url": url, "auth_mode": "destination"}
    if oauth:
        out["oauth"] = {"destination": "D", **oauth}
    return out


@pytest.mark.parametrize("server, expected", [
    (entry("builtin:git", allow_push=True), WRITES),
    (entry("builtin:git", allow_pull_request=True), WRITES),
    (entry("builtin:jira", allow_comment=True), WRITES),
    (entry("builtin:bitbucket", allow_comment=True), WRITES),
    (entry("builtin:bitbucket", allow_comment=True, allow_approve=True), WRITES),
    (entry("Builtin:Bitbucket/", allow_approve="true"), WRITES),
    (entry("builtin:sharepoint", allow_upload=True), WRITES),
    (entry("builtin:odata", services=["s"], allow_write=True), WRITES),
    (entry("BUILTIN:ODATA ", allow_write="yes"), WRITES),
    (entry("builtin:outlook", allow_send=True), WRITES),
    (entry("builtin:gmail", allow_send=True), WRITES),
    (entry("builtin:teams", allow_send=True), WRITES),
    (entry("builtin:slack", allow_send=True), WRITES),
    (entry("builtin:smtp", allow_send=True), WRITES),
    (entry("builtin:reconcile"), BACKGROUND),
    ({"url": "builtin:reconcile", "auth_mode": "none"}, BACKGROUND),
    (entry("builtin:hana", systems=[{"name": "a", "destination": "D"}], allow_select=True), None),
    (entry("builtin:ariba"), None),
    (entry("builtin:git", allow_push=False), None),
    (entry("builtin:jira"), None),
    (entry("builtin:odata", services=["s"]), None),
    (entry("builtin:outlook", allow_send=False), None),
    (entry("builtin:bitbucket", allow_approve=False), None),
    (entry("builtin:sharepoint", upload_folder="F"), None),
    ({"url": "https://mcp.example.com/mcp", "auth_mode": "jwt"}, None),
    ({"url": "https://mcp.example.com/mcp", "auth_mode": "oauth2",
      "oauth": {"allow_write": True}}, None),
])
def test_refresh_problem_per_entry(server, expected) -> None:
    assert rules.refresh_problem([server]) == expected


def test_refresh_problem_reads_every_entry_and_ignores_junk() -> None:
    assert rules.refresh_problem(None) is None
    assert rules.refresh_problem("x") is None
    assert rules.refresh_problem(["x", {"url": None}, {}]) is None
    servers = [entry("builtin:hana"), entry("builtin:jira", allow_comment=True)]
    assert rules.refresh_problem(servers) == WRITES


def test_the_rules_share_the_connector_constants() -> None:
    from agents.connectors import config

    for url in config.SENDING_URLS:
        assert rules.refresh_problem([entry(url, allow_send=True)]) == WRITES
    for url, switches in config.WRITE_SWITCHES.items():
        for switch in switches:
            assert rules.refresh_problem([entry(url, **{switch: True})]) == WRITES


# --- agents and the agents they reach -------------------------------------------------

def agent(name: str, *servers: dict, peers=()) -> AgentConfig:
    primary = servers[0] if servers else {"url": "https://mcp.example.com/mcp",
                                          "auth_mode": "none"}
    return AgentConfig(
        name=name, description="d", instructions="i",
        mcp_url=primary["url"], auth_mode=primary["auth_mode"],
        oauth_json=json.dumps(primary["oauth"]) if "oauth" in primary else None,
        extra_servers_json=json.dumps(list(servers[1:])) if len(servers) > 1 else None,
        peers_json=json.dumps(list(peers)))


@pytest.fixture
async def db():
    await init_db()
    async with SessionLocal() as s:
        await s.execute(delete(ChatUserAgent))
        await s.execute(delete(AgentConfig))
        await s.commit()
        yield s
        await s.execute(delete(ChatUserAgent))
        await s.execute(delete(AgentConfig))
        await s.commit()


async def add(s, *rows):
    s.add_all(rows)
    await s.commit()
    return rows


async def test_the_orchestrator_never_refreshes(db) -> None:
    assert await rules.agent_problem(db, RefTarget("orchestrator", "Orchestrator")) == (
        "it is the orchestrator")


async def test_an_admin_agent_by_its_own_servers(db) -> None:
    clean, writer, reader = await add(
        db, agent("clean"),
        agent("writer", {"url": "https://mcp.example.com/mcp", "auth_mode": "jwt"},
              entry("builtin:odata", services=["s"], allow_write=True)),
        agent("reader", entry("builtin:hana"), entry("builtin:ariba")))
    assert await rules.agent_problem(db, RefTarget("admin", "clean", admin_row=clean)) is None
    assert await rules.agent_problem(db, RefTarget("admin", "reader", admin_row=reader)) is None
    assert await rules.agent_problem(db, RefTarget("admin", "writer", admin_row=writer)) == WRITES


async def test_a_peer_two_levels_deep_with_a_write_switch(db) -> None:
    front, *_ = await add(
        db, agent("front", peers=["middle"]), agent("middle", peers=["back", "front"]),
        agent("back", entry("builtin:git", allow_push=True)))
    assert await rules.agent_problem(db, RefTarget("admin", "front", admin_row=front)) == (
        "an agent it delegates to can write, send or approve")


async def test_a_disabled_peer_counts_and_reconcile_on_a_peer_is_named(db) -> None:
    front, peer = await add(db, agent("front2", peers=["recon"]),
                            agent("recon", entry("builtin:reconcile")))
    peer.enabled = False
    await db.commit()
    assert await rules.agent_problem(db, RefTarget("admin", "front2", admin_row=front)) == (
        "an agent it delegates to starts background runs")


async def test_a_peer_beyond_the_delegation_bound_is_not_reached(db) -> None:
    depth = rules.MAX_PEER_DEPTH
    chain = [agent(f"d{i}", peers=[f"d{i + 1}"]) for i in range(depth + 1)]
    chain.append(agent(f"d{depth + 1}", entry("builtin:smtp", allow_send=True)))
    await add(db, *chain)
    assert await rules.agent_problem(db, RefTarget("admin", "d0", admin_row=chain[0])) is None
    assert await rules.agent_problem(db, RefTarget("admin", "d1", admin_row=chain[1])) == (
        "an agent it delegates to can write, send or approve")


async def test_its_own_problem_wins_over_a_peers(db) -> None:
    own, _ = await add(db, agent("own", entry("builtin:reconcile"), peers=["w"]),
                       agent("w", entry("builtin:jira", allow_comment=True)))
    assert await rules.agent_problem(db, RefTarget("admin", "own", admin_row=own)) == BACKGROUND


def personal(name: str, consults: list[str]) -> ChatUserAgent:
    return ChatUserAgent(principal="user@example.com", name=name, name_key=name.casefold(),
                         instructions="i", consults_json=json.dumps(consults))


async def test_a_personal_agent_by_the_agents_it_consults(db) -> None:
    await add(db, agent("safe"), agent("unsafe", entry("builtin:sharepoint", allow_upload=True)),
              agent("relay", peers=["unsafe"]))
    mine_safe, mine_unsafe, mine_relay, mine_gone = await add(
        db, personal("A", ["safe"]), personal("B", ["safe", "unsafe"]),
        personal("C", ["relay"]), personal("D", ["nobody"]))
    consults = "an agent it consults can write, send or approve"
    assert await rules.agent_problem(db, RefTarget("mine", "A", user_row=mine_safe)) is None
    assert await rules.agent_problem(db, RefTarget("mine", "B", user_row=mine_unsafe)) == consults
    assert await rules.agent_problem(db, RefTarget("mine", "C", user_row=mine_relay)) == consults
    # Its only consult does not exist: it has no way to data (final fix round).
    assert await rules.agent_problem(db, RefTarget("mine", "D", user_row=mine_gone)) == (
        rules.NO_CONSULT)


async def test_a_target_without_its_row_is_refused(db) -> None:
    assert await rules.agent_problem(db, RefTarget("admin", "x")) == "it is no longer available"
    assert await rules.agent_problem(db, RefTarget("mine", "x")) == "it is no longer available"
    assert await rules.agent_problem(db, RefTarget("other", "x")) == "it is no longer available"


# --- configuration that cannot be read fails closed --------------------------------

UNREADABLE = "it has a configuration that cannot be read"


def raw_agent(name: str, *, oauth_json=None, extra_servers_json=None, peers_json=None,
              url: str = "builtin:odata") -> AgentConfig:
    return AgentConfig(name=name, description="d", instructions="i", mcp_url=url,
                       auth_mode="destination", oauth_json=oauth_json,
                       extra_servers_json=extra_servers_json, peers_json=peers_json)


@pytest.mark.parametrize("columns", [
    {"oauth_json": '{"services": ["s"], "allow_write": true'},  # cut short
    {"oauth_json": '{"allow_send": true,}', "url": "builtin:outlook"},
    {"oauth_json": "[]"},
    {"oauth_json": '"allow_write"'},
    {"oauth_json": "   "},
    {"extra_servers_json": '[{"url": "builtin:git", "oauth": {"allow_push": true}'},
    {"extra_servers_json": '{"url": "builtin:git"}'},
    {"extra_servers_json": '[{"oauth": {"allow_push": true}}]'},
    {"extra_servers_json": '[{"url": ""}]'},
    {"extra_servers_json": '[{"url": 5}]'},
    {"extra_servers_json": '["builtin:git"]'},
    {"extra_servers_json": '[{"url": "builtin:git", "oauth": "allow_push"}]'},
    {"peers_json": '["a", '},
    {"peers_json": '[{"name": "w"}]'},
    {"peers_json": '"w"'},
])
async def test_an_unreadable_column_is_a_refusal(db, columns) -> None:
    row, = await add(db, raw_agent("broken", **columns))
    assert await rules.agent_problem(db, RefTarget("admin", "broken", admin_row=row)) == (
        UNREADABLE)


async def test_an_unreadable_peer_or_consult_is_a_refusal(db) -> None:
    front, _ = await add(db, agent("front3", peers=["bad"]),
                         raw_agent("bad", extra_servers_json="not json"))
    assert await rules.agent_problem(db, RefTarget("admin", "front3", admin_row=front)) == (
        "an agent it delegates to has a configuration that cannot be read")
    mine, = await add(db, personal("E", ["bad"]))
    assert await rules.agent_problem(db, RefTarget("mine", "E", user_row=mine)) == (
        "an agent it consults has a configuration that cannot be read")


async def test_a_personal_agents_unreadable_consults_are_a_refusal(db) -> None:
    for raw in ('["safe"', '{"a": 1}', '[1]'):
        row = ChatUserAgent(principal="user@example.com", name="F", name_key="f",
                            instructions="i", consults_json=raw)
        assert await rules.agent_problem(db, RefTarget("mine", "F", user_row=row)) == (
            UNREADABLE)


async def test_healthy_raw_columns_still_pass(db) -> None:
    row, = await add(db, raw_agent(
        "healthy", oauth_json='{"services": ["s"]}',
        extra_servers_json='[{"url": "builtin:hana", "auth_mode": "destination", '
                           '"oauth": {"systems": []}}, {"url": "https://mcp.example.com"}]',
        peers_json="[]"))
    assert await rules.agent_problem(db, RefTarget("admin", "healthy", admin_row=row)) is None
    empty, = await add(db, raw_agent("empty", oauth_json="", extra_servers_json="",
                                     peers_json=""))
    assert await rules.agent_problem(db, RefTarget("admin", "empty", admin_row=empty)) is None
    mine = ChatUserAgent(principal="user@example.com", name="G", name_key="g",
                         instructions="i", consults_json="")
    # Readable, but no consult at all: no way to data.
    assert await rules.agent_problem(db, RefTarget("mine", "G", user_row=mine)) == (
        rules.NO_CONSULT)


# --- the texts -------------------------------------------------------------------------

def test_every_rule_text_starts_with_it_and_each_derived_text_is_pinned() -> None:
    own = [rules.WRITES, rules.BACKGROUND, rules.UNREADABLE]
    assert all(text.startswith("it ") for text in own)
    assert [rules._through(rules._DELEGATES, t) for t in own] == [
        "an agent it delegates to can write, send or approve",
        "an agent it delegates to starts background runs",
        "an agent it delegates to has a configuration that cannot be read",
    ]
    assert [rules._through(rules._CONSULTS, t) for t in own] == [
        "an agent it consults can write, send or approve",
        "an agent it consults starts background runs",
        "an agent it consults has a configuration that cannot be read",
    ]
    assert rules.ORCHESTRATOR == "it is the orchestrator"
    assert rules.GONE == "it is no longer available"


def test_the_peer_bound_is_the_registrys() -> None:
    from agents import registry

    assert rules.MAX_PEER_DEPTH == registry.MAX_DELEGATION_DEPTH


# --- a personal agent needs a usable consult (final fix round) ------------------------

async def test_a_personal_agent_without_a_usable_consult_is_refused(db) -> None:
    off, hidden, _ = await add(db, agent("off"), agent("hidden"), agent("ok"))
    off.enabled = 0
    hidden.expose_chat = 0
    await db.commit()
    none, only_off, mixed = await add(db, personal("H", []), personal("I", ["off", "hidden"]),
                                      personal("J", ["off", "ok"]))
    assert rules.NO_CONSULT == "it consults no agent that is available"
    assert await rules.agent_problem(db, RefTarget("mine", "H", user_row=none)) == rules.NO_CONSULT
    assert await rules.agent_problem(db, RefTarget("mine", "I", user_row=only_off)) == (
        rules.NO_CONSULT)
    assert await rules.agent_problem(db, RefTarget("mine", "J", user_row=mixed)) is None


# --- the write rule mirrors agent_tools_problem (T4) -----------------------------------

def _write_entries() -> list[dict]:
    from agents.connectors import config

    out = [entry(config.APPROVING_URL, allow_comment=True, allow_approve=True),
           entry(config.WRITING_URL, services=["s"], allow_write=True)]
    out += [entry(url, allow_send=True) for url in sorted(config.SENDING_URLS)]
    out += [entry(url, **{switch: True})
            for url, switches in sorted(config.WRITE_SWITCHES.items()) for switch in switches]
    return out


@pytest.mark.parametrize("server", _write_entries())
def test_every_write_the_connector_rule_refuses_is_refused_here(server) -> None:
    from agents.connectors.config import agent_tools_problem

    assert agent_tools_problem([server]) is not None
    assert rules.refresh_problem([server]) == WRITES


def test_the_never_connector_urls_are_the_ones_this_rule_allows_or_names() -> None:
    """NEVER_URLS of the connector rule: reconcile is refused here too (it
    runs in the background); hana and ariba are the two read-only built-ins
    the refresh rule allows on purpose."""
    from agents.connectors.config import NEVER_URLS

    assert NEVER_URLS == {"builtin:hana", "builtin:ariba", rules.RECONCILE_URL}


def test_the_public_helpers_keep_their_private_aliases() -> None:
    from agents.connectors import config
    from agents.webchat import channel_rules

    assert config._url_of is config.url_of and config._switch_on is config.switch_on
    assert channel_rules._reachable is channel_rules.reachable


# --- the loaded build's configuration (stale build) ------------------------------------

def cfg(name: str, *servers: dict, peers=()) -> dict:
    return {"name": name, "mcp_servers": list(servers), "peers": list(peers)}


def test_build_problem_judges_the_builds_configuration() -> None:
    target = RefTarget("admin", "reader")
    clean = [cfg("reader", entry("builtin:hana"))]
    assert rules.build_problem(clean, target) is None
    stale = [cfg("reader", entry("builtin:jira", allow_comment=True))]
    assert rules.build_problem(stale, target) == WRITES
    peer = [cfg("reader", peers=["poster"]), cfg("poster", entry("builtin:smtp", allow_send=True))]
    assert rules.build_problem(peer, target) == (
        "an agent it delegates to can write, send or approve")
    assert rules.build_problem([cfg("other")], target) == rules.GONE
    assert rules.build_problem(None, target) is None  # a stand-in build judges nothing


def test_build_problem_of_a_personal_agent_follows_its_consults() -> None:
    mine = RefTarget("mine", "M", user_row=personal("M", ["reader", "missing"]))
    configs = [cfg("reader", peers=["poster"]),
               cfg("poster", entry("builtin:git", allow_push=True))]
    assert rules.build_problem(configs, mine) == "an agent it consults can write, send or approve"
    assert rules.build_problem([cfg("reader")], mine) is None
    assert rules.build_problem([], RefTarget("orchestrator", "o")) == rules.ORCHESTRATOR


def test_the_build_keeps_the_oauth_switches_in_its_configs() -> None:
    """BuildResult.configs is to_dict(): only the client secret is masked."""
    row = agent("w", entry("builtin:odata", services=["s"], allow_write=True,
                           client_secret="x"))
    [server] = row.to_dict()["mcp_servers"]
    assert server["oauth"]["allow_write"] is True and server["oauth"]["client_secret"] == ""
    assert rules.refresh_problem(row.to_dict()["mcp_servers"]) == WRITES



def test_a_column_nested_too_deep_for_recursion_is_unreadable() -> None:
    deep = "[" * 100_000 + "]" * 100_000
    assert rules._parsed(deep, lambda v: True) is False
