"""The migration's dry run reads the schema of a SAP HANA HDI registry.

Found by the first dry run on a landscape with an HDI registry: the script
ended with ``NoSuchTableError``. ``plan_migration`` asks the dialect's
inspector whether the ``connectors`` table and the marker column exist, and
sqlalchemy-hana's inspector looks in its default schema when it is given
none. That default is ``SELECT CURRENT_USER FROM DUMMY``, the runtime user's
own schema, while the tables live in the HDI container's schema, which is the
connection's CURRENT_SCHEMA (the app's own statements are unqualified and so
work). On HANA the dry run now reads CURRENT_SCHEMA through the same
connection and passes it to both inspector calls; on every other dialect it
passes nothing, as before (Postgres resolves an unqualified name through the
connection's ``search_path``, which is ``PG_SCHEMA`` alone when that is set).

There is no HANA here: the inspector is a stand-in on a connection whose
dialect is sqlalchemy-hana's, and the one new statement is compiled for HANA.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_dry_run_hana_schema.py -q
"""

from __future__ import annotations

import importlib.util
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

from sqlalchemy import exc as sa_exc  # noqa: E402
from sqlalchemy_hana.dialect import HANAHDBCLIDialect  # noqa: E402

from agents.connectors import migration  # noqa: E402
from agents.db import SessionLocal, init_db  # noqa: E402

CONTAINER = "ACME_REGISTRY_HDI_1"


def _load_dry_run() -> Any:
    spec = importlib.util.spec_from_file_location(
        "connectors_migration_dry_run_hana",
        ROOT / "scripts" / "connectors_migration_dry_run.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


dry_run = _load_dry_run()


class _Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar(self) -> Any:
        return self.value

    def scalar_one(self) -> Any:
        return self.value


class _SyncConn:
    """A sync connection as ``run_sync`` hands it over: a dialect and
    ``execute``, which answers CURRENT_SCHEMA."""

    def __init__(self, dialect: Any) -> None:
        self.dialect = dialect
        self.executed: list[Any] = []

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _Result:
        self.executed.append(statement)
        return _Result(CONTAINER)


class _Inspector:
    """Records the schema each call was given."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    def get_columns(self, table: str, schema: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append(("get_columns", table, schema))
        return [{"name": "id"}, {"name": "connectors_migrated_at"}]

    def has_table(self, table: str, schema: Any = None, **kw: Any) -> bool:
        self.calls.append(("has_table", table, schema))
        return True


class _AsyncConn:
    def __init__(self, sync: _SyncConn) -> None:
        self.sync = sync

    async def run_sync(self, fn: Any) -> Any:
        return fn(self.sync)


class _Session:
    def __init__(self, sync: _SyncConn) -> None:
        self.conn = _AsyncConn(sync)

    async def connection(self) -> _AsyncConn:
        return self.conn


class _OtherDialect:
    name = "postgresql"


async def test_on_hana_both_inspector_calls_get_the_current_schema(monkeypatch):
    dialect = HANAHDBCLIDialect()
    sync = _SyncConn(dialect)
    seen = _Inspector()
    monkeypatch.setattr(migration, "inspect", lambda _conn: seen)

    assert await migration._schema(_Session(sync)) == (True, True)

    assert [(call, table) for call, table, _ in seen.calls] == [
        ("get_columns", "orchestrator_config"), ("has_table", "connectors")]
    schemas = {schema for _, _, schema in seen.calls}
    assert len(schemas) == 1
    (schema,) = schemas
    # What the dialect sends to SYS.TABLES is the container's schema, as
    # CURRENT_SCHEMA answered it.
    assert schema is not None and dialect.denormalize_name(schema) == CONTAINER
    assert len(sync.executed) == 1


def test_the_current_schema_statement_compiles_for_hana_with_a_from():
    compiled = str(migration.CURRENT_SCHEMA.compile(dialect=HANAHDBCLIDialect()))
    assert " ".join(compiled.split()).upper() == "SELECT CURRENT_SCHEMA FROM DUMMY"


async def test_on_other_dialects_nothing_is_read_and_no_schema_is_passed(monkeypatch):
    sync = _SyncConn(_OtherDialect())
    seen = _Inspector()
    monkeypatch.setattr(migration, "inspect", lambda _conn: seen)

    assert await migration._schema(_Session(sync)) == (True, True)

    assert [schema for _, _, schema in seen.calls] == [None, None]
    assert sync.executed == []


# --- the failure line names the step, never a table, schema or user ----------------


async def test_a_failed_schema_read_names_the_step_and_the_class(monkeypatch):
    await init_db()

    class Broken:
        def get_columns(self, *args: Any, **kwargs: Any) -> Any:
            raise sa_exc.NoSuchTableError("orchestrator_config in ACME_SCHEMA")

        def has_table(self, *args: Any, **kwargs: Any) -> bool:
            return False

    monkeypatch.setattr(migration, "inspect", lambda _conn: Broken())
    async with SessionLocal() as session:
        with pytest.raises(migration.PlanFailed) as caught:
            await migration.plan_migration(session)
        await session.rollback()
    assert caught.value.step == "while reading the schema"
    assert caught.value.error_class == "NoSuchTableError"
    assert "ACME_SCHEMA" not in str(caught.value)
    assert "orchestrator_config" not in str(caught.value)


def test_the_script_prints_the_step_and_the_class_only(monkeypatch, capsys):
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise migration.PlanFailed("while reading the schema", "NoSuchTableError")

    monkeypatch.setattr(dry_run, "report", broken)
    assert dry_run.main() == 1
    assert capsys.readouterr().out == (
        "the dry run failed while reading the schema (NoSuchTableError); "
        "nothing was written\n")
