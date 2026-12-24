"""Connector library, task 2: the one-time move of ``share_tools`` into the
catalogue (``agents/connectors/migration.py``) and its dry run
(``scripts/connectors_migration_dry_run.py``).

Once per database (``connectors_migrated_at``): every sharing agent becomes an
``agent_tools`` entry, audience = its tier, switched off with one WARNING when
it holds what an offered agent may not; users named in ``tools_json`` get
enablement rows and their personal agents ``connectors_json``. A second start
changes nothing, and an entry the admin deleted is not made again. The dry run
names agents and fixed rules, and counts personal agents and users: never a
user id or the name of a personal agent.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_migration.py -q
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from sqlalchemy import delete, select, update  # noqa: E402

from agents.connectors import migration  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatUserAgent,
    ChatUserConnector,
    Connector,
    OrchestratorConfig,
    SessionLocal,
    get_agent_by_name,
    init_db,
    upsert_agent,
)

_spec = importlib.util.spec_from_file_location(
    "connectors_migration_dry_run", ROOT / "scripts" / "connectors_migration_dry_run.py")
dry_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dry_run)

NOTES = [{"url": "builtin:sapnotes", "auth_mode": "none"}]
SENDING = [{"url": "builtin:outlook", "auth_mode": "destination",
            "oauth": {"destination": "MAIL", "mailbox": "ops@example.com",
                      "allow_send": True}}]
ARIBA = [{"url": "builtin:ariba", "auth_mode": "destination", "oauth": {"destination": "ARIBA"}}]
ALICE, BOB, CAROL, DAVE = (f"{n}@example.com" for n in ("alice", "bob", "carol", "dave"))
SENDING_RULE = ("an agent offered as a connector may not hold a builtin:outlook entry with "
                "allow_send")


@pytest.fixture(autouse=True)
async def clean_db() -> Any:
    await init_db()

    async def wipe() -> None:
        async with SessionLocal() as s:
            for model in (ChatConfirmation, ChatUserConnector, Connector, ChatUserAgent,
                          AgentConfig):
                await s.execute(delete(model))
            await s.execute(update(OrchestratorConfig).values(connectors_migrated_at=None))
            await s.commit()

    await wipe()
    yield
    await wipe()


async def add_agent(name: str, servers: list | None = None, *, share: bool = True,
                    **kw: Any) -> None:
    async with SessionLocal() as s:
        await upsert_agent(s, name=name, description=kw.pop("description", "Reads notes"),
                           instructions="i", mcp_servers=servers or NOTES, **kw)
        # The column as an older version left it: the payload no longer sets it.
        await s.execute(update(AgentConfig).where(AgentConfig.name == name)
                        .values(share_tools=1 if share else 0))
        await s.commit()


async def add_personal(principal: str, name: str, tools: list[str] | None) -> str:
    async with SessionLocal() as s:
        row = ChatUserAgent(principal=principal, name=name, name_key=name.casefold(),
                            description="", instructions="i",
                            tools_json=None if tools is None else json.dumps(tools))
        s.add(row)
        await s.commit()
        return row.id


async def the_landscape() -> dict[str, str]:
    await add_agent("Notes Reader")
    await add_agent("Expert", tier="advanced", expose_chat=False)
    await add_agent("Mailer", SENDING)
    await add_agent("Quiet", share=False)
    return {
        "alice": await add_personal(ALICE, "Alices helper", ["Notes Reader", "Mailer"]),
        "alice2": await add_personal(ALICE, "Second helper", ["Notes Reader"]),
        "bob": await add_personal(BOB, "Bobs helper", ["Notes Reader", "Expert"]),
        "carol": await add_personal(CAROL, "Carols helper", ["Gone"]),
        "dave": await add_personal(DAVE, "Daves helper", None),
    }


async def entries() -> dict[str, Connector]:
    async with SessionLocal() as s:
        return {row.slug: row for row in await cs.list_connectors(s)}


async def personal(personal_id: str) -> ChatUserAgent:
    async with SessionLocal() as s:
        return await s.get(ChatUserAgent, personal_id)


async def enabled_of(principal: str) -> set[str]:
    async with SessionLocal() as s:
        return await cs.user_enabled_ids(s, principal)


async def shares(name: str) -> int:
    async with SessionLocal() as s:
        return (await get_agent_by_name(s, name)).share_tools


# --- the migration -------------------------------------------------------------


async def test_every_sharing_agent_becomes_an_entry_by_its_rules(caplog):
    ids = await the_landscape()
    with caplog.at_level(logging.WARNING, logger="agents.connectors.migration"):
        counts = await migration.migrate_once()
    assert counts == {"enabled": 2, "disabled": 1, "kept": 0, "refused": 0,
                      "personal_agents": 4, "enablements": 3}
    rows = await entries()
    assert sorted(rows) == ["expert", "mailer", "notes_reader"]
    notes, expert, mailer = rows["notes_reader"], rows["expert"], rows["mailer"]
    assert (notes.type, notes.name, notes.description, notes.audience, notes.enabled) == (
        "agent_tools", "Notes Reader", "Reads notes", "everyone", 1)
    assert cs.config_of(notes) == {"agent": "Notes Reader"}
    assert (expert.audience, expert.enabled) == ("advanced", 1)
    assert mailer.enabled == 0
    assert f"agent Mailer is offered as connector mailer, switched off: {SENDING_RULE}" in (
        caplog.text)
    assert [await shares(n) for n in ("Notes Reader", "Expert", "Mailer", "Quiet")] == [
        1, 1, 0, 0]
    # Users keep exactly the tools that survived.
    assert await enabled_of(ALICE) == {notes.id}
    assert await enabled_of(BOB) == {notes.id, expert.id}
    assert await enabled_of(CAROL) == set() and await enabled_of(DAVE) == set()
    assert json.loads((await personal(ids["alice"])).connectors_json) == [notes.id]
    assert json.loads((await personal(ids["bob"])).connectors_json) == [notes.id, expert.id]
    # Carol's agent had tools and keeps none rather than every connector.
    assert json.loads((await personal(ids["carol"])).connectors_json) == []
    assert (await personal(ids["dave"])).connectors_json is None
    async with SessionLocal() as s:
        assert (await s.get(OrchestratorConfig, 1)).connectors_migrated_at is not None


async def test_it_runs_once_and_never_remakes_a_deleted_entry():
    await the_landscape()
    assert await migration.migrate_once() is not None
    rows = await entries()
    async with SessionLocal() as s:
        await cs.delete_connector(s, rows["notes_reader"].id)
    assert await migration.migrate_once() is None
    await init_db()
    assert sorted(await entries()) == ["expert", "mailer"]
    assert await shares("Notes Reader") == 0


async def test_an_agent_an_entry_names_already_is_left_alone():
    await add_agent("Notes Reader")
    async with SessionLocal() as s:
        await cs.create_connector(s, {
            "slug": "mine", "type": "agent_tools", "name": "Mine", "description": "",
            "enabled": False, "audience": "everyone", "config": {"agent": "Notes Reader"}},
            principal="admin")
        await s.execute(update(AgentConfig).values(share_tools=1))
        await s.commit()
    counts = await migration.migrate_once()
    assert counts["kept"] == 1 and sorted(await entries()) == ["mine"]
    # Derived from then on: the entry is switched off.
    assert await shares("Notes Reader") == 0


async def test_a_failure_writes_nothing_and_runs_again(monkeypatch, caplog):
    await the_landscape()

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom with a secret value")

    monkeypatch.setattr(cs, "sync_share_tools", broken)
    with caplog.at_level(logging.WARNING):
        assert await migration.migrate_once() is None
    assert "RuntimeError" in caplog.text and "secret value" not in caplog.text
    assert await entries() == {}
    assert await shares("Mailer") == 1
    async with SessionLocal() as s:
        assert (await s.get(OrchestratorConfig, 1)).connectors_migrated_at is None
    monkeypatch.undo()
    assert (await migration.migrate_once())["enabled"] == 2


async def test_the_start_runs_it():
    await add_agent("Notes Reader")
    await init_db()
    assert list(await entries()) == ["notes_reader"]


async def test_a_user_gets_at_most_the_enable_limit():
    names = [f"Agent {i:02d}" for i in range(cs.MAX_ENABLED + 2)]
    for name in names:
        await add_agent(name)
    await add_personal(ALICE, "Wide", names[:5])
    await add_personal(ALICE, "Wider", names[5:])
    counts = await migration.migrate_once()
    assert counts["enablements"] == cs.MAX_ENABLED
    assert len(await enabled_of(ALICE)) == cs.MAX_ENABLED


def test_slugs_are_made_free_and_valid():
    assert migration.slug_for("Notes Reader", set()) == "notes_reader"
    assert migration.slug_for("Notes Reader", {"notes_reader"}) == "notes_reader_2"
    assert migration.slug_for("Notes Reader", {"notes_reader", "notes_reader_2"}) == (
        "notes_reader_3")
    assert migration.slug_for("123 go", set()) == "a_123_go"
    assert migration.slug_for("--", set()) == "a"
    long = migration.slug_for("A very long agent name indeed", set())
    assert long == "a_very_long_agent_name_i" and len(long) == 24
    assert migration.slug_for("A very long agent name indeed", {long}) == (
        "a_very_long_agent_name_2")


def test_a_description_is_made_one_an_entry_may_hold():
    assert migration.description_for(" a\u0007b\n\tc ") == "ab\n\tc"
    assert len(migration.description_for("x" * 900)) == 500
    assert migration.description_for(None) == ""


# --- the dry run ---------------------------------------------------------------


async def test_the_dry_run_lists_each_agent_with_counts_and_no_user():
    await the_landscape()
    await add_agent("Buyer", ARIBA)
    lines = await dry_run.report()
    assert lines == [
        "connectors migration dry run (nothing is written)",
        'agent "Buyer": becomes connector "buyer", audience everyone, LEFT DISABLED '
        "(an agent offered as a connector may not hold a builtin:ariba entry); named by no "
        "personal agent",
        'agent "Expert": becomes connector "expert", audience advanced, enabled; named by 1 '
        "personal agent(s) of 1 user(s)",
        f'agent "Mailer": becomes connector "mailer", audience everyone, LEFT DISABLED '
        f"({SENDING_RULE}); named by 1 personal agent(s) of 1 user(s), who lose these tools",
        'agent "Notes Reader": becomes connector "notes_reader", audience everyone, enabled; '
        "named by 3 personal agent(s) of 2 user(s)",
        "summary: 2 enabled, 2 left disabled, 0 already offered, 0 not offered",
        "1 personal agent(s) of 1 user(s) also name an agent that no longer shares its "
        "tools: that name is dropped",
        "1 personal agent(s) of 1 user(s) have no tool list of their own: they use every "
        "connector their user enables",
    ]
    text = "\n".join(lines)
    for private in (ALICE, BOB, CAROL, DAVE, "alice", "helper", "Wide"):
        assert private not in text
    # Nothing was written.
    assert await entries() == {}
    async with SessionLocal() as s:
        assert (await s.get(OrchestratorConfig, 1)).connectors_migrated_at is None
        assert (await s.execute(select(ChatUserConnector))).scalars().all() == []


WRITERS = {
    "Pusher": ({"url": "builtin:git", "auth_mode": "destination",
                "oauth": {"destination": "GIT", "provider": "github",
                          "repositories": ["acme/app"], "allow_push": True}},
               "a builtin:git entry with allow_push"),
    "Commenter": ({"url": "builtin:jira", "auth_mode": "destination",
                   "oauth": {"destination": "JIRA", "project": "ACME", "allow_comment": True}},
                  "a builtin:jira entry with allow_comment"),
    "Reviewer": ({"url": "builtin:bitbucket", "auth_mode": "destination",
                  "oauth": {"destination": "BB", "workspace": "acme", "allow_comment": True}},
                 "a builtin:bitbucket entry with allow_comment"),
    "Uploader": ({"url": "builtin:sharepoint", "auth_mode": "destination",
                  "oauth": {"destination": "SP", "site": "example.sharepoint.com:/sites/acme",
                            "library": "Documents", "upload_folder": "Reports",
                            "allow_upload": True}},
                 "a builtin:sharepoint entry with allow_upload"),
}


async def test_every_write_switch_leaves_the_entry_disabled_and_the_dry_run_says_why():
    for name, (server, _rule) in WRITERS.items():
        await add_agent(name, [server])
    lines = await dry_run.report()
    for name, (_server, rule) in WRITERS.items():
        assert (f'agent "{name}": becomes connector "{name.lower()}", audience everyone, '
                f"LEFT DISABLED (an agent offered as a connector may not hold {rule}); "
                "named by no personal agent") in lines
    assert lines[-2] == "summary: 0 enabled, 4 left disabled, 0 already offered, 0 not offered"
    counts = await migration.migrate_once()
    assert (counts["enabled"], counts["disabled"]) == (0, 4)
    assert all(row.enabled == 0 for row in (await entries()).values())
    assert [await shares(name) for name in WRITERS] == [0, 0, 0, 0]


async def test_the_dry_run_after_the_migration_says_nothing_changes():
    await the_landscape()
    await migration.migrate_once()
    lines = await dry_run.report()
    assert lines[0] == "connectors migration dry run (nothing is written)"
    assert lines[1].startswith("the migration ran on this database at ")
    assert lines[1].endswith(": it will not run again; the agent_tools connectors now:")
    # The entries there are, then the personal agents without a list (Dave's).
    assert lines[2:] == [
        'connector "expert": offers agent "Expert", audience advanced, enabled',
        'connector "mailer": offers agent "Mailer", audience everyone, disabled',
        'connector "notes_reader": offers agent "Notes Reader", audience everyone, enabled',
        "1 personal agent(s) of 1 user(s) have no tool list of their own: they use every "
        "connector their user enables",
    ]


async def test_the_dry_run_names_an_agent_already_offered():
    await add_agent("Notes Reader")
    async with SessionLocal() as s:
        await cs.create_connector(s, {
            "slug": "mine", "type": "agent_tools", "name": "Mine", "description": "",
            "enabled": True, "audience": "everyone", "config": {"agent": "Notes Reader"}},
            principal="admin")
    await add_agent("Notes Reader")  # share_tools back to 1, as before 2.66.0
    lines = await dry_run.report()
    assert lines[1] == 'agent "Notes Reader": already offered as connector "mine"; nothing is made'
    assert lines[2] == "summary: 0 enabled, 0 left disabled, 1 already offered, 0 not offered"


async def test_the_dry_run_script_reports_a_failure_by_class(monkeypatch, capsys):
    def broken(*args: Any, **kwargs: Any) -> list[str]:
        raise RuntimeError("driver text with a password")

    monkeypatch.setattr(dry_run, "report", broken)
    assert dry_run.main() == 1
    out = capsys.readouterr().out
    assert out == "the dry run failed (RuntimeError); nothing was written\n"
