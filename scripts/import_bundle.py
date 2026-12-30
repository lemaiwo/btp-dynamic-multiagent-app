"""Import an agent config bundle (docs/*.config.json) into the registry DB.

The committed bundles carry no ``client_secret`` -- see tests/test_agent_bundles.py
-- so this fills the blanks from a credentials file before importing, and never
prints a secret. Two modes:

    python scripts/import_bundle.py docs/gmail-sap-arc1-assistant.config.json
        Import into the DB named by DATABASE_URL (default: ./agents_registry.db).

    python scripts/import_bundle.py <bundle> --out filled.json
        Write the same bundle with secrets filled in and import nothing. Use it
        to feed the admin's Import (POST /admin/api/import) on a landscape this machine cannot reach
        directly, then delete the file.

Agents are written one by one, each in its own commit, through the storage
gate (``upsert_agent``). A refused agent is rolled back, reported as
``FAIL   agent <name>: <rule>`` (the rule names the field, never the value) and
skipped; the others are still imported, and the script exits 1. That differs
from ``POST /admin/api/import``, which writes nothing at all when any entry is
refused (one transaction, all-or-nothing). ``expose_invoke`` (and
``share_tools``, ``expose_joule`` and ``channel_safe``) must be a JSON boolean here: the HTTP
import's lax boolean
reads the string "true" as true, so the script refuses any other value rather
than silently storing "off".

The bundle's InA queries (``ina_queries``) are written before the agents, one
by one in the same way, so an agent may name a query its bundle brings; a
refused query is ``FAIL   ina query <name>: <rule>`` (by its position when
the entry has no usable name), and an entry must say ``enabled``, as for the
HTTP import. Nothing is removed: this script has no ``replace``.

Since 2.66.0 ``share_tools`` is derived from the connector catalogue: an
agent the bundle carries with ``share_tools: true`` that no ``agent_tools``
entry names yet gets one by the migration's rules
(``agents.connectors.bundle.offer_old_sharers``, a ``note`` line says which);
``false`` changes nothing.

The script writes the database from outside the app, so a running app does
not see the rows until its agents are rebuilt: press Reload in the admin (or
``POST /admin/api/reload``), or restart the app. The HTTP import reloads by
itself.

Secrets come from --secrets (a Google client_secret_*.json, or a flat
{"<url>": {"client_secret": "..."}} map). Without it, the repo root is searched
for a client_secret_*.json, which covers builtin:gmail.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _google_secret(path: Path) -> str:
    """The client_secret out of a Google OAuth client download."""
    data = json.loads(path.read_text(encoding="utf-8"))
    section = data.get("web") or data.get("installed") or data
    return str(section.get("client_secret") or "")


def _secret_for(url: str, secrets_file: Path | None) -> str:
    if secrets_file is None:
        return ""
    data = json.loads(secrets_file.read_text(encoding="utf-8"))
    entry = data.get(url)
    if isinstance(entry, dict) and entry.get("client_secret"):
        return str(entry["client_secret"])
    # Not a per-URL map: treat it as a Google client download.
    return _google_secret(secrets_file)


def fill_secrets(bundle: dict, secrets_file: Path | None) -> list[str]:
    """Fill blank client_secrets in place. Returns the URLs still missing one."""
    missing: list[str] = []
    for agent in bundle.get("agents") or []:
        for server in agent.get("mcp_servers") or []:
            oauth = server.get("oauth")
            if not isinstance(oauth, dict) or oauth.get("dcr"):
                continue
            if "client_id" not in oauth or oauth.get("client_secret"):
                continue
            secret = _secret_for(str(server.get("url", "")), secrets_file)
            if secret:
                oauth["client_secret"] = secret
            else:
                missing.append(f"{agent.get('name')} -> {server.get('url')}")
    return missing


ENABLED_REQUIRED = "enabled: Field required"
EXPOSE_INVOKE_NOT_BOOLEAN = "expose_invoke: must be a JSON boolean (true or false)"
SHARE_TOOLS_NOT_BOOLEAN = "share_tools: must be a JSON boolean (true or false)"
EXPOSE_JOULE_NOT_BOOLEAN = "expose_joule: must be a JSON boolean (true or false)"
CHANNEL_SAFE_NOT_BOOLEAN = "channel_safe: must be a JSON boolean (true or false)"
CHAT_MEMORY_NOT_BOOLEAN = "chat_memory: must be a JSON boolean (true or false)"


async def import_bundle(bundle: dict) -> list[str]:
    """Import the bundle; answers the names of the agents that were refused.

    Every agent is written (and committed) on its own through
    ``upsert_agent``, the storage gate: a refused agent (a ``ValueError``, for
    example an invoke ``result_schema`` outside the supported subset) is
    rolled back, reported with the gate's text (which names the field and the
    rule, never the value) and skipped; the others are still imported.
    """
    from agents.db import (  # noqa: PLC0415 - after sys.path setup
        SessionLocal,
        init_db,
        upsert_agent,
        upsert_skill,
    )

    await init_db()
    failed: list[str] = []
    async with SessionLocal() as session:
        for skill in bundle.get("skills") or []:
            await upsert_skill(
                session,
                name=skill["name"],
                description=skill["description"],
                content=skill["content"],
            )
            print(f"  skill  {skill['name']}")
        failed.extend(await _import_queries(session, bundle.get("ina_queries") or []))
        for agent in bundle.get("agents") or []:
            if "expose_invoke" in agent and not isinstance(agent["expose_invoke"], bool):
                failed.append(agent["name"])
                print(f"  FAIL   agent {agent['name']}: {EXPOSE_INVOKE_NOT_BOOLEAN}")
                continue
            # The same rule for the personal-agent tool switch.
            if "share_tools" in agent and not isinstance(agent["share_tools"], bool):
                failed.append(agent["name"])
                print(f"  FAIL   agent {agent['name']}: {SHARE_TOOLS_NOT_BOOLEAN}")
                continue
            # And for the SAP Joule switch.
            if "expose_joule" in agent and not isinstance(agent["expose_joule"], bool):
                failed.append(agent["name"])
                print(f"  FAIL   agent {agent['name']}: {EXPOSE_JOULE_NOT_BOOLEAN}")
                continue
            # And for "Safe for channels".
            if "channel_safe" in agent and not isinstance(agent["channel_safe"], bool):
                failed.append(agent["name"])
                print(f"  FAIL   agent {agent['name']}: {CHANNEL_SAFE_NOT_BOOLEAN}")
                continue
            # And for "Agent memory".
            if "chat_memory" in agent and not isinstance(agent["chat_memory"], bool):
                failed.append(agent["name"])
                print(f"  FAIL   agent {agent['name']}: {CHAT_MEMORY_NOT_BOOLEAN}")
                continue
            try:
                await upsert_agent(
                    session,
                    name=agent["name"],
                    description=agent["description"],
                    instructions=agent["instructions"],
                    mcp_servers=agent["mcp_servers"],
                    skills=agent.get("skills") or [],
                    enabled=agent.get("enabled", True),
                    expose_chat=agent.get("expose_chat", True),
                    expose_api=agent.get("expose_api", False),
                    api_slug=agent.get("api_slug") or None,
                    run_prompt=agent.get("run_prompt") or None,
                    run_timeout_seconds=agent.get("run_timeout_seconds", 1800),
                    # Invoke API settings: a bundle without the key keeps what
                    # is stored (an older export carries none of them).
                    # `upsert_agent` checks schema and limits and stores the
                    # switch only for the JSON boolean true.
                    **{key: agent[key] for key in (
                        "expose_invoke", "result_schema", "invoke_limits",
                    ) if key in agent},
                    # The access tier: absent (or null) keeps what is stored,
                    # a new agent is "basic"; `upsert_agent` refuses any
                    # value but "basic" / "advanced".
                    **({"tier": agent["tier"]} if agent.get("tier") is not None else {}),
                    # The SAP Joule switch: absent keeps, `upsert_agent`
                    # stores 1 only for the JSON boolean true.
                    **({"expose_joule": agent["expose_joule"]} if "expose_joule" in agent else {}),
                    # "Safe for channels": absent keeps, stored only for true.
                    **({"channel_safe": agent["channel_safe"]} if "channel_safe" in agent else {}),
                    # "Agent memory": absent keeps (a new agent: on), stored
                    # 1 only for true.
                    **({"chat_memory": agent["chat_memory"]} if "chat_memory" in agent else {}),
                )
            except ValueError as e:
                await session.rollback()
                failed.append(agent["name"])
                print(f"  FAIL   agent {agent['name']}: {e}")
                continue
            print(f"  agent  {agent['name']}")
            # Tools usable by personal agents: since 2.66.0 the connector
            # catalogue decides (`share_tools` is derived). An old bundle's
            # `true` makes the agent_tools entry the migration would make;
            # `false` is ignored.
            if agent.get("share_tools") is True:
                await _offer(session, agent["name"])
        await session.commit()
    return failed


async def _offer(session, name: str) -> None:
    """Offer an old bundle's sharing agent as a connector (when no entry
    names it yet), committed; each outcome is one line."""
    from agents.connectors.bundle import offer_old_sharers  # noqa: PLC0415

    notes: list[str] = []
    await offer_old_sharers(session, [name], principal="script:import_bundle", warnings=notes)
    await session.commit()
    for note in notes:
        print(f"  note   {note}")


async def _import_queries(session, queries: list) -> list[str]:
    """Write each InA query by name in its own commit; answers the refused
    ones (their name, or ``#<position>`` for an entry without a usable name).

    The storage gate (``validate_ina_query``, through ``upsert_ina_query``)
    names the field and the rule, never the value. An unchanged query is not
    rewritten, so an open admin tab's ``updated_at`` stays valid.
    """
    import re  # noqa: PLC0415

    from agents.db import upsert_ina_query  # noqa: PLC0415 - after sys.path setup
    from agents.ina.models import QUERY_NAME_RE  # noqa: PLC0415

    failed: list[str] = []
    for position, entry in enumerate(queries, start=1):
        name = entry.get("name") if isinstance(entry, dict) else None
        label = name if isinstance(name, str) and re.fullmatch(QUERY_NAME_RE, name) else (
            f"#{position}"
        )
        try:
            if isinstance(entry, dict) and "enabled" not in entry:
                raise ValueError(ENABLED_REQUIRED)
            outcome = await upsert_ina_query(session, entry)
        except ValueError as e:
            await session.rollback()
            failed.append(label)
            print(f"  FAIL   ina query {label}: {e}")
            continue
        print(f"  ina    {label}  ({outcome})")
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("bundle", type=Path)
    ap.add_argument("--secrets", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None, help="write filled bundle, do not import")
    args = ap.parse_args()

    secrets = args.secrets
    if secrets is None:
        found = sorted(ROOT.glob("client_secret_*.json"))
        secrets = found[0] if found else None

    bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
    missing = fill_secrets(bundle, secrets)
    for entry in missing:
        print(f"  WARN   no client_secret for {entry}", file=sys.stderr)

    if args.out:
        args.out.write_text(
            json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"  wrote  {args.out}  (contains secrets -- delete after use)")
        return 0

    from sqlalchemy.engine import make_url  # noqa: PLC0415

    from agents.db import DATABASE_URL  # noqa: PLC0415 - after sys.path setup

    # The URL holds the database password; this output ends up in terminals
    # and CI logs.
    print(f"  db     {make_url(DATABASE_URL).render_as_string(hide_password=True)}")
    failed = asyncio.run(import_bundle(bundle))
    print("  done   restart or reload the app to pick this up")
    return 1 if missing or failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
