"""``agents.document_shelf``: the in-memory shelf of the documents an agent
read, bounded by size and age.

Run:  python -m pytest tests/test_document_shelf.py
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

import pytest

from agents.document_shelf import DocumentShelf, ShelvedDocument

ROOT = Path(__file__).resolve().parent.parent


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def doc(document_id: str = "d1", size: int = 10, **over) -> ShelvedDocument:
    fields = dict(event_id="Doc1", supplier="S1", document_id=document_id,
                  data=b"x" * size, media_type="application/pdf",
                  file_name="offer.pdf", supplier_name="Supplier")
    fields.update(over)
    return ShelvedDocument(**fields)


def test_defaults():
    shelf = DocumentShelf()
    assert shelf.max_bytes == 48 * 1024 * 1024
    assert shelf.ttl_seconds == 1800.0


def test_the_document_is_frozen_and_its_repr_names_ids_only():
    d = doc(data=b"%PDF-SECRET", file_name="secret-offer.pdf",
            supplier_name="Secret Supplier")
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.file_name = "other"  # type: ignore[misc]
    shown = repr(d)
    assert "SECRET" not in shown
    assert "secret-offer.pdf" not in shown and "Secret Supplier" not in shown
    assert "Doc1" in shown and "S1" in shown and "d1" in shown


def test_put_then_get_by_event_supplier_and_document():
    shelf = DocumentShelf(clock=Clock())
    d = doc()
    shelf.put(d)
    assert shelf.get("Doc1", "S1", "d1") is d
    assert shelf.get("Doc1", "S2", "d1") is None
    assert shelf.get("Doc2", "S1", "d1") is None
    assert shelf.get("Doc1", "S1", "d2") is None


def test_a_put_of_the_same_key_replaces():
    shelf = DocumentShelf(max_bytes=25, clock=Clock())
    shelf.put(doc(size=10))
    newer = doc(size=12, file_name="newer.pdf")
    shelf.put(newer)
    assert shelf.get("Doc1", "S1", "d1") is newer
    # The replaced entry's bytes no longer count: another 12 still fit.
    shelf.put(doc("d2", size=12))
    assert shelf.get("Doc1", "S1", "d1") is newer
    assert shelf.get("Doc1", "S1", "d2") is not None


def test_an_entry_older_than_the_ttl_is_gone_at_the_next_get():
    clock = Clock()
    shelf = DocumentShelf(ttl_seconds=60, clock=clock)
    shelf.put(doc())
    clock.now += 59
    assert shelf.get("Doc1", "S1", "d1") is not None
    clock.now += 1
    assert shelf.get("Doc1", "S1", "d1") is None


def test_an_entry_older_than_the_ttl_is_gone_at_the_next_put():
    clock = Clock()
    shelf = DocumentShelf(max_bytes=15, ttl_seconds=60, clock=clock)
    shelf.put(doc("old", size=10))
    clock.now += 60
    shelf.put(doc("new", size=10))
    assert shelf.get("Doc1", "S1", "old") is None
    assert shelf.get("Doc1", "S1", "new") is not None


def test_get_does_not_extend_the_ttl():
    clock = Clock()
    shelf = DocumentShelf(ttl_seconds=60, clock=clock)
    shelf.put(doc())
    clock.now += 50
    assert shelf.get("Doc1", "S1", "d1") is not None
    clock.now += 10
    assert shelf.get("Doc1", "S1", "d1") is None


def test_over_max_bytes_the_oldest_go_first():
    clock = Clock()
    shelf = DocumentShelf(max_bytes=30, clock=clock)
    for n in range(3):
        shelf.put(doc(f"d{n}", size=10))
        clock.now += 1
    shelf.put(doc("d3", size=15))
    assert shelf.get("Doc1", "S1", "d0") is None
    assert shelf.get("Doc1", "S1", "d1") is None
    assert shelf.get("Doc1", "S1", "d2") is not None
    assert shelf.get("Doc1", "S1", "d3") is not None


def test_a_document_larger_than_max_bytes_is_not_kept():
    shelf = DocumentShelf(max_bytes=10, clock=Clock())
    shelf.put(doc("small", size=5))
    shelf.put(doc("big", size=11))
    assert shelf.get("Doc1", "S1", "big") is None
    # And it pushed nothing out.
    assert shelf.get("Doc1", "S1", "small") is not None


def test_a_too_large_replacement_drops_the_old_entry_of_that_key():
    shelf = DocumentShelf(max_bytes=10, clock=Clock())
    shelf.put(doc(size=5))
    shelf.put(doc(size=11))
    # The key now names bytes the shelf could not keep: no stale copy.
    assert shelf.get("Doc1", "S1", "d1") is None


def test_clear_empties_the_shelf():
    shelf = DocumentShelf(clock=Clock())
    shelf.put(doc())
    shelf.clear()
    assert shelf.get("Doc1", "S1", "d1") is None
    shelf.clear()  # twice is harmless


def test_the_module_imports_the_standard_library_only():
    tree = ast.parse((ROOT / "agents" / "document_shelf.py").read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
    assert names <= {"__future__", "collections", "dataclasses", "time", "typing"}, names
