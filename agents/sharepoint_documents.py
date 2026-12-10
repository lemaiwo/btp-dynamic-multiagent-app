"""``upload_document``: a PDF the agent read stored in the pinned upload folder.

The second write of ``builtin:sharepoint``, next to ``upload_workbook``
(:mod:`agents.sharepoint_upload`). It exists only when the entry may upload
(``upload_folder`` and ``allow_upload: true``) AND the registry handed the
toolset the agent's document shelf (:mod:`agents.document_shelf`); without a
shelf the toolset is what it was.

**The model never handles the bytes.** A reading tool of the same agent
(``builtin:ariba``'s ``read_document``) puts each PDF on the shelf; this tool
takes the ids the model already holds (event, supplier, document) and finds the
file there. Not on the shelf (never read, older than the shelf's 30 minutes, or
the build was reloaded meanwhile) is ``unknown_document``: read it first. This
module imports nothing of ``builtin:ariba``; the shelf is the only link.

**The name is the code's** (:func:`document_file_name`), deterministic, so a
second store of the same document hits Graph's ``conflictBehavior=fail`` and
answers ``already_stored`` (not an error). Folder read, the one PUT sent once,
the mapping of its answer and the budget per run are those of
:class:`agents.sharepoint_upload.FolderUpload`; this tool's budget is its own
(``MAX_RUN_DOCUMENT_UPLOADS``), not shared with the workbook's.

Every refusal is ``{"error": {code, message, hint?}}`` with a fixed text; no
file name, supplier name, URL or Graph text goes into a log line or an error.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

from agents.sharepoint_tools import SharePointLibrary
from agents.sharepoint_upload import (
    ERROR_CODES as _WORKBOOK_CODES,
)
from agents.sharepoint_upload import (
    FolderUpload,
    _SendOnce,
    _web_url,
)
from agents.sharepoint_workbook import Refused

__all__ = ["register_documents", "document_file_name", "DocumentUpload", "event_id_ok",
           "document_id_ok", "EVENT_ID_RE", "DOCUMENT_ID_RE",
           "MAX_RUN_DOCUMENT_UPLOADS", "ERROR_CODES", "PDF_TYPE"]

PDF_TYPE = "application/pdf"
# What one agent run (pydantic-ai's `ctx.run_id`) may store.
MAX_RUN_DOCUMENT_UPLOADS = 6
# The ids that go into the file name: exactly the forms ``builtin:ariba``
# takes and answers (its ``_ID_RE`` for an event, ``_DOCUMENT_ID_RE`` for its
# opaque document id), repeated here rather than imported so this module never
# imports ``agents.ariba_*``; a test pins the two equal. An event id of dots
# only is refused, as there.
EVENT_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DOCUMENT_ID_RE = re.compile(r"d[0-9a-f]{1,64}")
_DOTS_RE = re.compile(r"\.+")
MAX_SUPPLIER_ARG = 256
SUPPLIER_PART_CHARS = 40
NAME_PART_CHARS = 60
_OUTSIDE = re.compile(r"[^A-Za-z0-9 _.-]")
_UNDERSCORES = re.compile(r"_{2,}")
_PDF_SUFFIX = re.compile(r"\.pdf$", re.IGNORECASE)
_EDGES = " ._"

ERROR_CODES = (_WORKBOOK_CODES - {"invalid_name", "invalid_sheets", "name_taken"}) | {
    "invalid_id", "unknown_document", "unsupported_type"}


def _part(value: str, limit: int) -> str:
    """``value`` with every character outside ``[A-Za-z0-9 _.-]`` made ``_``,
    runs of ``_`` collapsed, edges stripped, cut to ``limit`` (and stripped
    again: a cut may end in a space or a dot)."""
    text = _UNDERSCORES.sub("_", _OUTSIDE.sub("_", value)).strip(_EDGES)
    return text[:limit].strip(_EDGES)


def document_file_name(doc: Any) -> str:
    """``<event_id>_<supplier part>_<name part>_<document_id>.pdf``.

    The supplier part is the supplier's name (its id when the name is blank
    or nothing of it is left), the name part the file name without a
    trailing ``.pdf`` (``file`` when nothing is left). No clock: the same
    document always gets the same name. The two ids are checked by the
    caller (:func:`event_id_ok`, :func:`document_id_ok`)."""
    supplier = _part(doc.supplier_name or "", SUPPLIER_PART_CHARS) \
        or _part(doc.supplier, SUPPLIER_PART_CHARS) or "supplier"
    name = _part(_PDF_SUFFIX.sub("", doc.file_name or ""), NAME_PART_CHARS) or "file"
    return f"{doc.event_id}_{supplier}_{name}_{doc.document_id}.pdf"


def event_id_ok(value: Any) -> bool:
    """An event id ``builtin:ariba`` takes (not dots alone)."""
    return isinstance(value, str) and EVENT_ID_RE.fullmatch(value) is not None \
        and _DOTS_RE.fullmatch(value) is None


def document_id_ok(value: Any) -> bool:
    """A document id of the form ``builtin:ariba`` answers."""
    return isinstance(value, str) and DOCUMENT_ID_RE.fullmatch(value) is not None


class DocumentUpload(FolderUpload):
    """One entry's document upload: the shelf, the folder, the client."""

    what = "document"
    budget_message = "this run already stored its documents; start a new run for more"

    def __init__(self, http: httpx.AsyncClient, library: SharePointLibrary, folder: str,
                 shelf: Any) -> None:
        super().__init__(http, library, folder)
        self._shelf = shelf

    def _max_run_uploads(self) -> int:
        return MAX_RUN_DOCUMENT_UPLOADS

    def _consumed(self, result: dict[str, Any]) -> bool:
        # A document already in the folder stored nothing now.
        return result.get("already_stored") is not True and super()._consumed(result)

    async def store_in_run(self, run_id: str | None, event_id: Any, supplier: Any,
                           document_id: Any) -> dict[str, Any]:
        return await self._in_budget(
            run_id, lambda: self.store(event_id, supplier, document_id))

    async def store(self, event_id: Any, supplier: Any, document_id: Any) -> dict[str, Any]:
        send = _SendOnce(self._http.auth)
        return await self._guarded(
            send, lambda: self._store(send, event_id, supplier, document_id))

    async def _store(self, send: _SendOnce, event_id: Any, supplier: Any,
                     document_id: Any) -> dict[str, Any]:
        if not (event_id_ok(event_id) and document_id_ok(document_id) and isinstance(supplier, str)
                and 0 < len(supplier) <= MAX_SUPPLIER_ARG):
            raise Refused("invalid_id", "the event, supplier or document id is not one "
                          "this tool takes", "use the ids list_documents answered")
        doc = self._shelf.get(event_id, supplier, document_id)
        if doc is None:
            raise Refused("unknown_document", "this document was not read in the last "
                          "30 minutes", "read it with read_document first, then store it")
        if doc.media_type != PDF_TYPE:
            raise Refused("unsupported_type", "only PDF documents are stored")
        file_name = document_file_name(doc)
        drive = await self._library.drive_id()
        folder_id = await self._folder_id(drive)
        try:
            answer = await self._put(send, drive, folder_id, file_name, doc.data, PDF_TYPE)
        except Refused as refused:
            if refused.code == "name_taken":
                return {"stored": False, "already_stored": True, "file_name": file_name}
            raise
        return {"stored": True, "file_name": file_name, "size": self._stored_size(answer),
                "web_url": _web_url(answer.get("webUrl"), self._host)}


def register_documents(toolset: FunctionToolset, http: httpx.AsyncClient,
                       library: SharePointLibrary, folder: str, shelf: Any) -> None:
    """Adds ``upload_document`` to ``toolset``. Call only for an entry whose
    ``allow_upload`` is exactly ``true`` and an agent with a document shelf."""
    target = DocumentUpload(http, library, folder, shelf)

    async def upload_document(ctx: RunContext[Any], event_id: str, supplier: str,
                              document_id: str) -> dict[str, Any]:
        """Store a document you read with `read_document` in the SharePoint
        folder an administrator configured.

        Store each document right after reading it: only documents read in the
        last 30 minutes can be stored (`unknown_document` otherwise: read it
        again first). The file name is chosen for you from the event, the
        supplier and the document. Answers `stored: true` with `file_name`,
        `size` and `web_url` (null when unknown). `already_stored: true` means
        the folder already holds this document: that is fine and not an error.
        An `error` object means nothing was stored, EXCEPT the code
        `upload_outcome_unknown`: then it may have been; never store it again,
        tell the user to check the folder. Never repeat a store by yourself.
        One run stores at most 6 documents (`upload_budget` beyond that).

        Args:
            event_id: The event's id, as `read_document` was given it.
            supplier: The supplier's id, as `read_document` was given it.
            document_id: The document's id, as `list_documents` answered it.
        """
        return await target.store_in_run(getattr(ctx, "run_id", None), event_id,
                                          supplier, document_id)

    toolset.tool(upload_document)
