"""The document shelf of one agent: the files a tool read, kept in memory
for a while so another tool of the same agent can store them elsewhere
without the model ever handling their bytes.

``builtin:ariba``'s ``read_document`` puts each PDF it handed to the model
here; a later tool (the SharePoint upload) finds it again by the ids the
model already holds (event, supplier, document). The registry builds one
shelf per agent row that has both an Ariba entry and a SharePoint entry
that may upload, never one shared between agents, and clears it when it
retires the build.

Bounded twice: by age (``ttl_seconds``, not extended by a read: a document
is only offered for as long as the run that read it plausibly lasts) and
by size (``max_bytes`` over all entries, oldest out first; a document
larger than the whole shelf is not kept). In memory, per process: a
restart or a reload empties it, and another app instance has its own.

Standard library only, no ``agents.*`` import (pinned by a test), so both
toolsets can import it without importing each other.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable

DEFAULT_MAX_BYTES = 48 * 1024 * 1024
DEFAULT_TTL_SECONDS = 1800.0

_Key = tuple[str, str, str]


@dataclass(frozen=True)
class ShelvedDocument:
    """One document as the reading tool got it. ``data``, ``file_name`` and
    ``supplier_name`` stay out of the ``repr``: a log line or a traceback must
    carry neither a supplier's file nor a file or supplier name, only ids."""

    event_id: str
    supplier: str
    document_id: str
    data: bytes = field(repr=False)
    media_type: str
    file_name: str = field(repr=False)
    supplier_name: str = field(repr=False)


class DocumentShelf:
    """Documents by (event, supplier, document id), bounded by age and size.

    Not locked: every method is synchronous and awaits nothing, so on one
    event loop no call interleaves with another."""

    def __init__(self, max_bytes: int = DEFAULT_MAX_BYTES,
                 ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        # Oldest first: key -> (document, monotonic time put).
        self._entries: OrderedDict[_Key, tuple[ShelvedDocument, float]] = OrderedDict()
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._entries)

    def _drop(self, key: _Key) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= len(entry[0].data)

    def _expire(self, now: float) -> None:
        while self._entries:
            key, (_, put_at) = next(iter(self._entries.items()))
            if now - put_at < self.ttl_seconds:
                return
            self._drop(key)

    def put(self, doc: ShelvedDocument) -> None:
        """Keeps ``doc``, replacing an entry of the same key. One larger than
        the whole shelf is not kept, and the key's older copy goes with it:
        the key must never answer bytes other than the latest read's."""
        now = self._clock()
        self._expire(now)
        key = (doc.event_id, doc.supplier, doc.document_id)
        self._drop(key)
        size = len(doc.data)
        if size > self.max_bytes:
            return
        while self._entries and self._bytes + size > self.max_bytes:
            self._drop(next(iter(self._entries)))
        self._entries[key] = (doc, now)
        self._bytes += size

    def get(self, event_id: str, supplier: str, document_id: str) -> ShelvedDocument | None:
        """The document, while it is younger than the ttl; reading it does
        not make it younger."""
        self._expire(self._clock())
        entry = self._entries.get((event_id, supplier, document_id))
        return entry[0] if entry is not None else None

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0
