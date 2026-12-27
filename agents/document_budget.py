"""How many documents one agent run may hand to the model.

A document a tool hands over (a PDF as ``BinaryContent``) stays in the run's
context and is sent again with every further model request of that run, so
one run reads at most ``max_documents`` documents, ``max_pages`` pages and
``max_bytes`` bytes. The numbers and rules are those of ``builtin:ariba``'s
``read_document`` (``agents/ariba_tools.py``), which keeps its own copy for
now:

- a run is pydantic-ai's ``ctx.run_id``; a call without one (or with a value
  that is not a string) shares ONE bucket;
- :meth:`RunDocumentBudget.check` before the download (one more document, one
  page, the listed size), :meth:`RunDocumentBudget.spend` after it (the page
  bound and the bytes read): only a document that passes both is counted, so a
  refused document consumes nothing;
- every access, a refused one too, keeps the entry alive: it is dropped
  ``idle_seconds`` after its LAST use, and the table holds at most
  ``max_runs`` entries (the least recently used dropped first);
- the entry a check read is the one the spend counts on: when another run's
  access pushed it out of the table in between, it is put back, so an
  eviction never starts a run from zero.

Neither method awaits, so two calls of one run in one event loop cannot both
pass on the same remainder. Standard library only.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MAX_DOCUMENTS = 6
MAX_PAGES = 60
MAX_BYTES = 25 * 1024 * 1024
MAX_RUNS = 256
IDLE_SECONDS = 3600.0


class BudgetExceeded(Exception):
    """The run has read as many documents (pages, bytes) as one run may."""


@dataclass
class _Spent:
    documents: int = 0
    pages: int = 0
    size: int = 0
    used_at: float = 0.0


def _count(value: Any) -> int:
    """A count as a non-negative int (anything else counts as 0)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


class RunDocumentBudget:
    """The spent documents, pages and bytes per run (see the module text)."""

    def __init__(self, max_documents: int = MAX_DOCUMENTS, max_pages: int = MAX_PAGES,
                 max_bytes: int = MAX_BYTES, max_runs: int = MAX_RUNS,
                 idle_seconds: float = IDLE_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_documents = max_documents
        self.max_pages = max_pages
        self.max_bytes = max_bytes
        self.max_runs = max_runs
        self.idle_seconds = idle_seconds
        self._clock = clock
        self._table: OrderedDict[str, _Spent] = OrderedDict()
        # The entry each run's last check read (see `spend`); a spend takes it
        # out, so only checks of refused documents linger (until idle). Twice
        # the table, so an eviction from the table does not also drop it.
        self._held: OrderedDict[str, _Spent] = OrderedDict()

    def __len__(self) -> int:
        return len(self._table)

    @staticmethod
    def _key(run_id: Any) -> str:
        return run_id if isinstance(run_id, str) else ""

    @staticmethod
    def _bound(table: OrderedDict[str, _Spent], limit: int) -> None:
        while len(table) > limit:
            table.popitem(last=False)

    def _keep(self, key: str, spent: _Spent, now: float) -> None:
        """``spent`` as the run's most recent entry; idle entries dropped."""
        for table in (self._table, self._held):
            for old in [k for k, v in table.items() if now - v.used_at > self.idle_seconds]:
                del table[old]
        spent.used_at = now
        self._table[key] = spent
        self._table.move_to_end(key)
        self._bound(self._table, self.max_runs)

    def _over(self, spent: _Spent, pages: int, size: int) -> bool:
        return (spent.documents + 1 > self.max_documents
                or spent.pages + pages > self.max_pages
                or spent.size + size > self.max_bytes)

    def check(self, run_id: Any, *, pages: int = 1, size: int = 0) -> None:
        """Before the download: may the run read one more document of
        ``pages`` pages and ``size`` bytes (the listed size, 0 when unknown)?
        :class:`BudgetExceeded` if not; nothing is counted either way."""
        key, now = self._key(run_id), self._clock()
        spent = self._table.get(key)
        if spent is None or now - spent.used_at > self.idle_seconds:
            spent = _Spent()
        self._keep(key, spent, now)
        self._held[key] = spent
        self._held.move_to_end(key)
        self._bound(self._held, 2 * self.max_runs)
        if self._over(spent, _count(pages), _count(size)):
            raise BudgetExceeded()

    def spend(self, run_id: Any, pages: int, size: int) -> None:
        """After the download: count one document of ``pages`` pages and
        ``size`` bytes, on the entry the run's check read (put back when it
        was pushed out meanwhile). :class:`BudgetExceeded`, and nothing
        counted, when it does not fit."""
        key, now = self._key(run_id), self._clock()
        held = self._held.pop(key, None)
        # The table's entry when the run still has one (the current counts);
        # the held one only when the table lost it since the check.
        spent = self._table.get(key)
        if spent is None:
            spent = held
        if spent is None or now - spent.used_at > self.idle_seconds:
            spent = _Spent()
        self._keep(key, spent, now)
        pages, size = _count(pages), _count(size)
        if self._over(spent, pages, size):
            raise BudgetExceeded()
        spent.documents += 1
        spent.pages += pages
        spent.size += size


__all__ = ["IDLE_SECONDS", "MAX_BYTES", "MAX_DOCUMENTS", "MAX_PAGES", "MAX_RUNS",
           "BudgetExceeded", "RunDocumentBudget"]
