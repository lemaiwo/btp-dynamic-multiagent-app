"""Connector library, fix round 1 of task 2: the migration's dry run on the
database of a landscape that still runs 2.65.0 (HANA schema generation 21).

The owner reads the dry run BEFORE the deploy that migrates, so it must work
where the gen-22 objects do not exist yet: no ``connectors``,
``chat_user_connectors`` or ``chat_confirmations`` table, no
``chat_user_agents.connectors_json``, no ``orchestrator_config.
connectors_migrated_at``, no ``mcp_oauth_tokens.account_label``. It reads only
the columns it needs, by name, and a missing marker column means "not
migrated yet". The database here is a SQLite file of its own: the full models,
then every gen-22 object dropped again.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_dry_run_old_schema.py -q
"""

from __future__ import annotations

import importlib.util
import json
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

from sqlalchemy import insert, inspect, text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from agents.db import AgentConfig, Base, ChatUserAgent, OrchestratorConfig  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "connectors_migration_dry_run", ROOT / "scripts" / "connectors_migration_dry_run.py")
dry_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dry_run)

GEN22_TABLES = ("chat_confirmations", "chat_user_connectors", "connectors")
GEN22_COLUMNS = (("chat_user_agents", "connectors_json"),
                 ("orchestrator_config", "connectors_migrated_at"),
                 ("mcp_oauth_tokens", "account_label"))
NOTES = [{"url": "builtin:sapnotes", "auth_mode": "none"}]
ALICE, BOB = "alice@example.com", "bob@example.com"


@pytest.fixture
async def old_registry(tmp_path: Path) -> Any:
    """A registry of generation 21 with two sharing agents, one that sends,
    and three personal agents (one without a tool list of its own)."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'gen21.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for table in GEN22_TABLES:
            await conn.execute(text(f"DROP TABLE {table}"))
        for table, column in GEN22_COLUMNS:
            await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        await conn.execute(insert(OrchestratorConfig.__table__).values(id=1, instructions=""))
        for name, tier, oauth, share in (
            ("Notes Reader", "basic", None, 1),
            ("Mailer", "basic", {"destination": "MAIL", "mailbox": "ops@example.com",
                                 "allow_send": True}, 1),
            ("Quiet", "basic", None, 0),
        ):
            await conn.execute(insert(AgentConfig.__table__).values(
                name=name, description="Reads notes", instructions="i",
                mcp_url="builtin:outlook" if oauth else "builtin:sapnotes",
                auth_mode="destination" if oauth else "none",
                oauth_json=json.dumps(oauth) if oauth else None,
                tier=tier, share_tools=share))
        for principal, name, tools in ((ALICE, "Alices helper", ["Notes Reader", "Mailer"]),
                                       (BOB, "Bobs helper", ["Notes Reader"]),
                                       (BOB, "Bobs plain one", None)):
            await conn.execute(insert(ChatUserAgent.__table__).values(
                principal=principal, name=name, name_key=name.casefold(), description="",
                instructions="i", tools_json=None if tools is None else json.dumps(tools)))
    yield engine, async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_the_dry_run_reads_a_registry_of_generation_21(old_registry) -> None:
    engine, factory = old_registry
    lines = await dry_run.report(factory)
    assert lines == [
        "connectors migration dry run (nothing is written)",
        'agent "Mailer": becomes connector "mailer", audience everyone, LEFT DISABLED (an agent '
        "offered as a connector may not hold a builtin:outlook entry with allow_send); named by "
        "1 personal agent(s) of 1 user(s), who lose these tools",
        'agent "Notes Reader": becomes connector "notes_reader", audience everyone, enabled; '
        "named by 2 personal agent(s) of 2 user(s)",
        "summary: 1 enabled, 1 left disabled, 0 already offered, 0 not offered",
        "1 personal agent(s) of 1 user(s) have no tool list of their own: they use every "
        "connector their user enables",
    ]
    text_ = "\n".join(lines)
    for private in (ALICE, BOB, "helper", "plain"):
        assert private not in text_
    # Nothing was made: the schema is still the old one.
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    assert not tables & set(GEN22_TABLES)

