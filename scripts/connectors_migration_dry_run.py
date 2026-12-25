"""What the one-time connector migration of 2.66.0 would do to this registry.

Run it against a landscape's registry BEFORE deploying 2.66.0 there, and show
the list to the owner: the migration turns every admin agent that shares its
tools with personal agents (``share_tools``) into an ``agent_tools`` connector,
and an agent that holds a sending built-in, Ariba, OData writes, HANA,
reconcile or an approving Bitbucket entry is LEFT DISABLED, so the users of
its tools lose them (owner's decision of 2026-12-23).

``cf run-task`` uses the deployed droplet, which before the deploy is the old
version without this script, so it cannot be a task of the deployed app. Run it
as a task of a never-started, route-less copy of the 2.66.0 app that is bound
to the registry database service (the import of ``agents.db`` needs that
binding), or from a workstation with ``DATABASE_URL`` set::

    python scripts/connectors_migration_dry_run.py

A task of the deployed app only works once 2.66.0 is deployed, and then the
script reports the registry as already migrated. Locally it reads
``DATABASE_URL`` like the app. Per sharing agent one line:
the connector it becomes (slug, audience), enabled or left disabled and the
fixed rule why, and how many personal agents of how many users name it.
A last line counts the personal agents without a tool list of their own,
which use every connector their user enables. It reads only the columns it
needs, by name, so it runs on a registry that is still on 2.65.0 (no
connectors table, no marker column: "not migrated yet"); on a migrated one it
says so and lists the ``agent_tools`` connectors there are instead.
Agent and connector names are admin data; a user id or the name of a
personal agent is never printed, only counts. Nothing is written: the plan is
read in a transaction that is rolled back (``agents.connectors.migration.
plan_migration`` sends no writing statement). The same text is what the
migration logs as one WARNING per disabled entry when it runs.

On SAP HANA the tables are looked for in the connection's CURRENT_SCHEMA
(the HDI container's schema), not in the runtime user's own schema, which is
where sqlalchemy-hana's inspector looks by default.

A failure prints the step it failed in (a fixed text such as "while reading
the schema") and the error's class, never the driver's text, a table, a
schema, a user or a host. Exit code 0, or 1 on a failure.

Running it as a task of a copy of the app (the steps that worked on a
landscape): push the copy from a clean ``git archive`` of the commit, never
from a working folder (which has no ``.cfignore`` and would upload local
files); ``cf push --no-start`` builds no droplet, so stage the package and
set the droplet (``cf stage-package``, ``cf set-droplet``) before
``cf run-task``; and give the task more disk than the default
(``-k 2G`` was enough).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _counts(entry: Any) -> str:
    if not entry.personal_agents:
        return "named by no personal agent"
    return (f"named by {entry.personal_agents} personal agent(s) of {entry.users} "
            "user(s)")


def lines_of(plan: Any) -> list[str]:
    """The report of a ``MigrationPlan``."""
    out = ["connectors migration dry run (nothing is written)"]
    if plan.migrated_at is not None:
        out.append(f"the migration ran on this database at {plan.migrated_at.isoformat()}: "
                   "it will not run again; the agent_tools connectors now:")
        if not plan.existing_entries:
            out.append("no agent_tools connector")
        for entry in plan.existing_entries:
            agent = f'agent "{entry.agent}"' if entry.agent else "an agent that does not read"
            state = "enabled" if entry.enabled else "disabled"
            out.append(f'connector "{entry.slug}": offers {agent}, audience {entry.audience}, '
                       f"{state}")
        out.append(_without_list(plan))
        return out
    if not plan.entries:
        out.append("no admin agent shares its tools: the migration makes no connector")
    tally = {"enabled": 0, "disabled": 0, "kept": 0, "refused": 0}
    for entry in plan.entries:
        head = f'agent "{entry.agent}": '
        if entry.existing is not None:
            tally["kept"] += 1
            out.append(f'{head}already offered as connector "{entry.existing}"; nothing is made')
            continue
        if entry.refused is not None:
            tally["refused"] += 1
            out.append(f"{head}NOT OFFERED ({entry.refused}); {_counts(entry)}, "
                       "who lose these tools")
            continue
        made = f'{head}becomes connector "{entry.slug}", audience {entry.audience}, '
        if entry.problem is None:
            tally["enabled"] += 1
            out.append(f"{made}enabled; {_counts(entry)}")
        else:
            tally["disabled"] += 1
            lose = ", who lose these tools" if entry.personal_agents else ""
            out.append(f"{made}LEFT DISABLED ({entry.problem}); {_counts(entry)}{lose}")
    out.append(f"summary: {tally['enabled']} enabled, {tally['disabled']} left disabled, "
               f"{tally['kept']} already offered, {tally['refused']} not offered")
    if plan.stale_personal_agents:
        out.append(f"{plan.stale_personal_agents} personal agent(s) of {plan.stale_users} "
                   "user(s) also name an agent that no longer shares its tools: that name "
                   "is dropped")
    out.append(_without_list(plan))
    return out


def _without_list(plan: Any) -> str:
    """The personal agents that name no tool source of their own: they get
    every connector their user enables (the owner's answer 4)."""
    return (f"{plan.without_tool_list} personal agent(s) of {plan.without_tool_list_users} "
            "user(s) have no tool list of their own: they use every connector their user "
            "enables")


async def report(session_factory: Any = None) -> list[str]:
    """The report on the app's database (``session_factory``: tests)."""
    from agents.connectors.migration import plan_migration
    from agents.db import SessionLocal

    async with (session_factory or SessionLocal)() as session:
        try:
            plan = await plan_migration(session)
        finally:
            await session.rollback()
    return lines_of(plan)


def main() -> int:
    try:
        lines = asyncio.run(report())
    except Exception as exc:  # noqa: BLE001 - the class only, never the text
        # A step of plan_migration names itself (migration.PlanFailed: a fixed
        # step name and the class of the error, read here without importing
        # agents, whose import needs the database binding).
        step = getattr(exc, "step", None)
        error_class = getattr(exc, "error_class", None)
        if isinstance(step, str) and isinstance(error_class, str):
            print(f"the dry run failed {step} ({error_class}); nothing was written")
        else:
            print(f"the dry run failed ({type(exc).__name__}); nothing was written")
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
