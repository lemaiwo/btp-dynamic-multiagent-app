"""The per-run document budget (``agents/document_budget.py``): Ariba's
numbers and rules (``agents/ariba_tools.py`` ``read_document``), rewritten
against the shared class.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_document_budget.py -q
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents import document_budget as db  # noqa: E402
from agents.document_budget import BudgetExceeded, RunDocumentBudget  # noqa: E402

MB = 1024 * 1024


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def read(budget: RunDocumentBudget, run_id: str | None, *, pages: int = 1,
         size: int = 100, listed: int = 0) -> None:
    """One document as a reader takes it: the check before the download (the
    listed size), then the spend on what was read."""
    budget.check(run_id, size=listed)
    budget.spend(run_id, pages, size)


def test_the_defaults_are_aribas_numbers():
    budget = RunDocumentBudget()
    assert (budget.max_documents, budget.max_pages, budget.max_bytes) == (6, 60, 25 * MB)
    assert (budget.max_runs, budget.idle_seconds) == (256, 3600.0)


def test_the_seventh_document_of_a_run_is_refused_and_another_run_has_its_own():
    budget = RunDocumentBudget()
    for _ in range(6):
        read(budget, "r1")
    with pytest.raises(BudgetExceeded):
        budget.check("r1")
    with pytest.raises(BudgetExceeded):
        budget.spend("r1", 1, 1)
    read(budget, "r2")


def test_the_pages_of_a_run_are_bounded():
    budget = RunDocumentBudget(max_pages=3)
    read(budget, "r", pages=2)
    with pytest.raises(BudgetExceeded):
        budget.spend("r", 2, 1)
    # The refused one consumed nothing: one more page still fits.
    read(budget, "r", pages=1)
    with pytest.raises(BudgetExceeded):
        budget.check("r")


def test_sixty_pages_fit_and_the_sixty_first_does_not():
    budget = RunDocumentBudget()
    for _ in range(3):
        read(budget, "r", pages=20)
    with pytest.raises(BudgetExceeded):
        budget.check("r")  # one page more


def test_the_bytes_are_bounded_before_with_the_listed_size_and_after_with_what_was_read():
    budget = RunDocumentBudget(max_bytes=1000)
    with pytest.raises(BudgetExceeded):
        budget.check("r", size=1001)
    read(budget, "r", size=600)
    with pytest.raises(BudgetExceeded):
        budget.spend("r", 1, 401)
    read(budget, "r", size=400)
    with pytest.raises(BudgetExceeded):
        budget.check("r", size=1)


def test_a_refused_document_consumes_nothing():
    budget = RunDocumentBudget(max_documents=1)
    budget.check("r")  # then the file was refused (not a PDF, too many pages)
    budget.check("r")
    read(budget, "r")
    with pytest.raises(BudgetExceeded):
        budget.check("r")


def test_a_call_without_a_run_id_shares_one_bucket():
    budget = RunDocumentBudget(max_documents=1)
    read(budget, None)
    with pytest.raises(BudgetExceeded):
        budget.check(None)
    with pytest.raises(BudgetExceeded):
        budget.check(42)  # type: ignore[arg-type] - not a string: the same bucket
    read(budget, "r")


def test_the_table_is_bounded():
    budget = RunDocumentBudget(max_runs=2)
    for run in ("a", "b", "c", "d"):
        read(budget, run)
    assert len(budget) <= 2


def test_an_idle_run_is_dropped_after_an_hour():
    clock = Clock()
    budget = RunDocumentBudget(max_documents=1, clock=clock)
    read(budget, "r")
    clock.now += 3601
    read(budget, "r")  # a new budget
    assert len(budget) == 1


def test_a_long_run_keeps_its_budget_while_it_keeps_reading():
    # The hour counts from the run's LAST access, not its first.
    clock = Clock()
    budget = RunDocumentBudget(max_documents=2, clock=clock)
    read(budget, "long")
    clock.now += 3000
    read(budget, "long")
    clock.now += 3000
    with pytest.raises(BudgetExceeded):
        budget.check("long")
    # A refused call is an access too.
    clock.now += 3000
    with pytest.raises(BudgetExceeded):
        budget.check("long")


def test_an_eviction_between_check_and_spend_does_not_reset_the_counters():
    budget = RunDocumentBudget(max_documents=2, max_runs=1)
    read(budget, "r1")
    budget.check("r1")
    budget.check("intruder")  # another run's read pushes r1 out of the table
    budget.spend("r1", 1, 1)  # r1's entry is put back, with its first document
    with pytest.raises(BudgetExceeded):
        budget.check("r1")


def test_a_spend_counts_on_the_current_entry_before_an_older_held_one():
    budget = RunDocumentBudget(max_documents=3)
    read(budget, "r1")
    read(budget, "r1")
    current = budget._table["r1"]
    # A held entry left from an earlier check (white box: not the table's):
    # the spend must not count on it and lose the documents of the current.
    budget._held["r1"] = db._Spent(used_at=current.used_at)
    budget.spend("r1", 1, 1)
    assert budget._table["r1"] is current and current.documents == 3
    assert "r1" not in budget._held
    with pytest.raises(BudgetExceeded):
        budget.check("r1")


def test_bad_counts_never_lower_what_was_spent():
    budget = RunDocumentBudget(max_pages=2, max_bytes=100)
    read(budget, "r", pages=2, size=100)
    budget.spend("r", -5, -5)  # counts as 0 pages and 0 bytes
    with pytest.raises(BudgetExceeded):
        budget.check("r")  # pages were not lowered
    with pytest.raises(BudgetExceeded):
        budget.check("r", pages=0, size=1)  # bytes were not lowered


def test_the_module_imports_the_standard_library_only():
    source = Path(db.__file__).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            assert top == "__future__" or top in sys.stdlib_module_names, name
