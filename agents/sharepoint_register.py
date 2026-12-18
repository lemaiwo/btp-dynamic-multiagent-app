"""``update_register``: rows merged into one shared Excel register and written
back over exactly the version that was read.

The first OVERWRITE of ``builtin:sharepoint`` (:mod:`agents.sharepoint_upload`
only ever creates files). Registered only for an entry with a ``register``
(:func:`agents.sharepoint_views.register_config`), and then INSTEAD of
``upload_workbook``. Path, sheet and layout are configuration; the model sends
only rows, whose merge is :func:`agents.sharepoint_register_book.merge`.

**People edit the register at the same time**, so somebody else's change must
never be lost, and a write whose outcome is not known must never be reported
as a success or as a failure. One call, under one lock per toolset:

1. The rows are checked (``merge`` over no file) before anything is read.
2. The drive item is read by path, afresh on every round (no cached item,
   eTag or bytes): its id, ``eTag``, size and download location.
3. The bytes are downloaded through the credential-free client of
   :class:`agents.sharepoint_tools.SharePointFile` and merged in a worker
   thread, one parse at a time per process (``_parse``).
4. ONE ``PUT /drives/{d}/items/{id}/content`` with ``If-Match: <that eTag>``
   (measured on a real library: an old eTag is answered 412, content
   untouched). The eTag is never taken from a later read than the download.
   The download may already hold a newer version than the eTag says; then the
   If-Match fails and nothing is written, so bytes and eTag can never be
   mismatched in a write that lands.

A file that is not there is created from the rows alone, by name in its
parent folder with ``conflictBehavior=fail`` (the folder must exist; it is
never created). Nothing changed (every row as in the file): no PUT, the answer
says ``unchanged: true``.

**The answers of the write**, by HTTP status only, never Graph's text or
error code: 412 (changed meanwhile) and 409 (a create somebody else beat)
mean nothing was written: read, merge and write again, at most
:data:`MAX_WRITES` writes in all, then ``register_changed``. Only a register
missing at the FIRST read of a call is created: once the call has seen it (an
item read, or a create answered 409), a 404 on the write or on a later read
is ``register_gone`` (renamed, moved or deleted meanwhile; a new file would
fork the register), nothing written, nothing created, not repeated.
423 is ``register_locked`` (open and locked, in Excel), not retried. Other
4xx are the upload's refusals. Any 5xx, redirect, other 2xx, an answer that is
no drive item, a timeout or a lost connection once the request left is
``upload_outcome_unknown``, never repeated; calling again with the same rows
is safe, because rows are merged by key.

**At most :data:`MAX_RUN_UPDATES` calls per agent run**, a budget of its own
(:class:`agents.sharepoint_upload.FolderUpload`): a call that ends in a
refusal consumes nothing, a success or an unknown outcome does.

**``check_register()``**, registered with it, reads and checks the file the
same way (:func:`agents.sharepoint_register_book.check_file`, the checks of
``merge``) under the same lock, writes nothing and uses no budget: a run can
learn before a costly review that every update would be refused. A missing
file is fine when its folder exists; a configured ``documents_folder`` must
exist (``documents_folder_not_found``).

No path, file name, supplier, cell value or Graph text goes into a log line
or an error; the request lines are kept out of the log
(:func:`agents.sharepoint_tools.quiet_request_lines`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any, Callable
from urllib.parse import quote

import httpx
from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

from agents.outlook_tools import GRAPH_V1
from agents.sharepoint_register_book import MAX_ROWS_PER_CALL, check_file, merge
from agents.sharepoint_tools import (
    _ADMIN,
    SharePointFile,
    SharePointLibrary,
    _parse,
    quiet_request_lines,
)
from agents.sharepoint_upload import (
    ERROR_CODES as _UPLOAD_CODES,
)
from agents.sharepoint_upload import (
    ITEM_ID_RE,
    XLSX_TYPE,
    FolderUpload,
    _SendOnce,
    _web_url,
    utc_now,
)
from agents.sharepoint_views import REVIEWED_AT_COLUMN, RegisterConfig
from agents.sharepoint_workbook import MAX_FILE_BYTES, Refused

__all__ = ["register_update", "RegisterUpdate", "MAX_RUN_UPDATES", "MAX_WRITES",
           "ERROR_CODES", "describe"]

logger = logging.getLogger(__name__)

# Calls of `update_register` per agent run (pydantic-ai's `ctx.run_id`).
MAX_RUN_UPDATES = 3
# PUTs of one call: the first and two more after somebody else's change.
MAX_WRITES = 3
# The form of an eTag that goes into the If-Match header: printable ASCII,
# no edge space. Anything else is not sent.
ETAG_RE = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]{0,254}[\x21-\x7e])?")

UNKNOWN_HINT = ("calling again with the same rows is safe, because rows are merged by key; "
                "do it once, or tell the user to check the register")

ERROR_CODES = (_UPLOAD_CODES - {"invalid_name", "invalid_sheets", "name_taken"}) | {
    "invalid_rows", "register_layout", "register_locked", "register_changed", "register_gone",
    "not_a_workbook", "read_failed", "not_a_file", "download_failed",
    "download_redirect", "download_refused", "documents_folder_not_found"}


def _changed() -> Refused:
    return Refused("register_changed",
                   "the register was changed by someone else while it was being updated; "
                   "nothing of this call was written",
                   "try again later with the same rows")


def _gone() -> Refused:
    return Refused("register_gone",
                   "the register was there when this call started and is gone now; "
                   "nothing was written and no new file was created",
                   "check whether the register file was renamed, moved or deleted, "
                   "then try again")


class _Writes:
    """Whether the write in flight was handed to the transport, for
    ``FolderUpload._guarded``: an error after a refused write (a 412) and
    before the next one is sent is no unknown outcome, nothing was written."""

    def __init__(self) -> None:
        self._current: _SendOnce | None = None

    @property
    def sent(self) -> bool:
        return self._current is not None and self._current.sent

    def start(self, auth: httpx.Auth | None) -> _SendOnce:
        self._current = _SendOnce(auth)
        return self._current

    def refused(self) -> None:
        self._current = None


class RegisterUpdate(FolderUpload):
    """One entry's register: its file, its parent folder (for a create), the
    credential-free download and the lock of the toolset."""

    what = "register"
    budget_message = ("this run already updated the register 3 times; "
                      "start a new run for more")

    def __init__(self, http: httpx.AsyncClient, library: SharePointLibrary,
                 register: RegisterConfig, clock: Callable[[], datetime] | None = None,
                 *, download_transport: httpx.AsyncBaseTransport | None = None,
                 documents_folder: str | None = None) -> None:
        parent, _, name = register.path.rpartition("/")
        super().__init__(http, library, parent)
        self._register = register
        self._name = name
        self._clock = clock or utc_now
        # Only its credential-free download is used: the item is read here,
        # afresh each round, and nothing of it is cached.
        self._reader = SharePointFile(http, library.site, library.library, register.path,
                                      download_transport=download_transport)
        self._documents_folder = documents_folder
        # One update or check at a time per toolset.
        self._lock = asyncio.Lock()

    def _max_run_uploads(self) -> int:
        return MAX_RUN_UPDATES

    def _unknown(self) -> Refused:
        return Refused("upload_outcome_unknown",
                       "it is not known whether the register was written", UNKNOWN_HINT)

    async def update_in_run(self, run_id: str | None, rows: Any) -> dict[str, Any]:
        return await self._in_budget(run_id, lambda: self.update(rows))

    async def check(self) -> dict[str, Any]:
        """Whether an update could work now: the register read and checked
        exactly as an update reads it (:func:`check_file`, the checks of
        ``merge``), nothing written, no budget used. A missing register is
        fine when its folder exists; a configured documents folder must."""
        try:
            return await self._check()
        except Refused as refused:
            return refused.as_error()
        except Exception as e:  # noqa: BLE001 - a tool answers, it does not raise
            logger.warning("builtin:sharepoint: register check failed (%s)", type(e).__name__)
            return Refused("read_failed", "the register could not be read").as_error()

    async def _check(self) -> dict[str, Any]:
        async with self._lock:
            drive = await self._library.drive_id()
            item = await self._item(drive)
            if item is None:
                # The first update creates it, in a folder that must exist.
                await self._folder_id(drive)
                total = 0
            else:
                data = await self._reader.download(item.get("@microsoft.graph.downloadUrl"))
                total = await _parse(check_file, data, self._register)
            if self._documents_folder is not None:
                await self._documents_folder_there(drive)
        return {"ok": True, "exists": item is not None, "total_rows": total}

    async def _documents_folder_there(self, drive: str) -> None:
        """The documents folder is read, never created: every PDF copy into a
        missing one would fail. Its request line is kept out of the log."""
        missing = Refused("documents_folder_not_found",
                          "the configured documents folder was not found",
                          "an administrator must create the folder or correct the "
                          "documents folder of the SharePoint entry; nothing creates it")
        path = "/".join(quote(part, safe="") for part in self._documents_folder.split("/"))
        try:
            with quiet_request_lines():
                item = await self._library.get(
                    "documents_folder", f"/drives/{quote(drive, safe='!')}/root:/{path}",
                    **{"$select": "id,folder"})
        except Refused as refused:
            if refused.code == "documents_folder_not_found":
                raise missing from None
            raise
        if not isinstance(item.get("folder"), dict):
            raise missing

    async def update(self, rows: Any) -> dict[str, Any]:
        writes = _Writes()
        return await self._guarded(writes, lambda: self._update(writes, rows))  # type: ignore[arg-type]

    async def _update(self, writes: _Writes, rows: Any) -> dict[str, Any]:
        cfg = self._register
        now = self._clock()
        # The rows first, before anything is read: also the file to create.
        fresh = await _parse(merge, None, cfg, rows, now)
        async with self._lock:
            drive = await self._library.drive_id()
            # Once this call has seen the register (an item read, or a create
            # answered 409), it never creates one: a file gone afterwards was
            # renamed, moved or deleted, and a new one would fork its history.
            seen = False
            for _ in range(MAX_WRITES):
                item = await self._item(drive)
                if item is None and seen:
                    logger.warning("builtin:sharepoint: register gone during the update")
                    raise _gone()
                if item is None:
                    folder_id = await self._folder_id(drive)
                    send = writes.start(self._http.auth)
                    try:
                        answer = await self._put(send, drive, folder_id, self._name,
                                                 fresh.data, XLSX_TYPE)
                    except Refused as refused:
                        if refused.code != "name_taken":
                            raise
                        # Somebody created it meanwhile: nothing written.
                        logger.info("builtin:sharepoint: register created by someone else "
                                    "meanwhile; reading it")
                        writes.refused()
                        seen = True
                        continue
                    return self._answer(fresh, answer)
                seen = True
                item_id, etag = self._version(item)
                data = await self._reader.download(item.get("@microsoft.graph.downloadUrl"))
                merged = await _parse(merge, data, cfg, rows, now)
                if not merged.changed:
                    return self._answer(merged, item, unchanged=True)
                send = writes.start(self._http.auth)
                try:
                    answer = await self._put_url(
                        send, f"{GRAPH_V1}/drives/{quote(drive, safe='!')}/items/"
                              f"{item_id}/content",
                        merged.data, XLSX_TYPE, {"If-Match": etag}, self._update_refusal)
                except Refused as refused:
                    if refused.code != "register_changed":
                        raise
                    writes.refused()
                    continue
                return self._answer(merged, answer)
        logger.warning("builtin:sharepoint: register changed on every one of %d writes",
                       MAX_WRITES)
        raise _changed()

    async def _item(self, drive: str) -> dict[str, Any] | None:
        """The register's drive item, read now; ``None`` when there is none.
        The request line names the path and is kept out of the log."""
        path = "/".join(quote(part, safe="") for part in self._register.path.split("/"))
        try:
            with quiet_request_lines():
                item = await self._library.get(
                    "register", f"/drives/{quote(drive, safe='!')}/root:/{path}")
        except Refused as refused:
            if refused.code == "register_not_found":
                return None
            raise
        if not isinstance(item.get("file"), dict):
            raise Refused("not_a_file", "the configured register path is not a file", _ADMIN)
        size = item.get("size")
        if type(size) is int and size > MAX_FILE_BYTES:
            raise Refused("too_large", "the register is larger than this tool reads",
                          "archive older rows into another file")
        return item

    def _version(self, item: dict[str, Any]) -> tuple[str, str]:
        """The item id and eTag the write goes over, each in a form that may
        go into a URL path or a header; never Graph's text in an error."""
        item_id, etag = item.get("id"), item.get("eTag")
        if not isinstance(item_id, str) or ITEM_ID_RE.fullmatch(item_id) is None:
            logger.warning("builtin:sharepoint: the register's id is of another form")
            raise Refused("graph_error", "Microsoft Graph answered with an item id this tool "
                          "does not use")
        if not isinstance(etag, str) or ETAG_RE.fullmatch(etag) is None:
            # Without a version the write could not be held to it: none is made.
            logger.warning("builtin:sharepoint: the register has no usable eTag")
            raise Refused("graph_error", "Microsoft Graph answered without a version of "
                          "the register; nothing was written")
        return item_id, etag

    def _update_refusal(self, status: int) -> Refused:
        """The answer to the If-Match PUT other than 200 / 201. Status only:
        Graph answers an old eTag 412 with the code ``notAllowed``."""
        if status == 404:
            # The item read in this call is gone (renamed, moved or deleted):
            # nothing written, and nothing is created in its place.
            logger.warning("builtin:sharepoint: register gone before the write (HTTP 404)")
            return _gone()
        if status in (409, 412):
            logger.info("builtin:sharepoint: register changed meanwhile (HTTP %d); reading "
                        "it again", status)
            return _changed()
        if status == 423:
            logger.warning("builtin:sharepoint: register locked (HTTP 423)")
            return Refused("register_locked", "the register is open and locked by someone "
                           "(HTTP 423); nothing was written",
                           "try again later, when nobody has the file open")
        return self._refusal(status)

    def _answer(self, merged: Any, item: dict[str, Any], *,
                unchanged: bool = False) -> dict[str, Any]:
        return {
            "rows_written": merged.added + merged.updated,
            "added": merged.added,
            "updated": merged.updated,
            "total_rows": merged.total,
            "unchanged": unchanged,
            "web_url": _web_url(item.get("webUrl"), self._host),
        }


def describe(register: RegisterConfig) -> str:
    """The tool's description, naming the configured columns (an
    administrator's configuration, never data)."""
    columns = ", ".join(json.dumps(c, ensure_ascii=False) for c in register.columns)
    key = " + ".join(json.dumps(c, ensure_ascii=False) for c in register.key)
    own = [json.dumps(c, ensure_ascii=False) for c in register.manual_columns]
    stamp = json.dumps(REVIEWED_AT_COLUMN, ensure_ascii=False)
    manual = (f"Never send {', '.join(own)}: people fill those in and the app keeps them. "
              if own else "")
    ids = "".join(
        f"{json.dumps(c, ensure_ascii=False)} holds a plain identifier: only letters, "
        "digits, _ . - (1 to 64 characters), the id alone with nothing after it; for an "
        "event that is the event id, never a review key with @ and a date. "
        for c in register.identifier_columns
    )
    return (
        "Write rows into the shared register, the one Excel file an administrator "
        "configured; other people edit it too.\n\n"
        f"Each row is an object with exactly these keys: {columns}. A row is identified "
        f"by {key}: a row whose key is already in the register replaces that row, a new "
        "key adds one; every other row stays as it is. Keys are compared as text, "
        "ignoring upper/lower case and blanks around them; leading zeros count "
        "(\"00123\" and \"123\" are different keys; where the file or the row holds such "
        "a key as a number, the call is refused as `register_layout`). Send key values "
        "such as ids as TEXT, exactly as the source gives them, never as numbers. "
        f"{ids}A row "
        "replaces every column "
        "you send: null or an empty text empties a cell that had content, so send the "
        "full current value of every column. "
        f"{manual}Never send {stamp}: the app writes the time itself. "
        f"Send all rows of one RFP in one call (at most {MAX_ROWS_PER_CALL} rows).\n\n"
        "Answers `rows_written`, `added`, `updated`, `total_rows`, `unchanged` (true: "
        "every row was already as sent, nothing was written) and `web_url` (null when "
        "unknown). An `error` object means the register was not written, EXCEPT the code "
        "`upload_outcome_unknown`: then it may have been; calling again with the same rows "
        "is safe, because rows are merged by key. `register_locked`: someone has the file "
        "open; `register_changed`: others kept changing it; `register_gone`: the file was "
        "renamed, moved or deleted while this call ran; `register_layout` or "
        "`invalid_rows`: report it, do not guess. One run updates the register at most "
        f"{MAX_RUN_UPDATES} times (`upload_budget` beyond that).\n\n"
        "Args:\n"
        "    rows: The rows, one object per row with exactly the keys named above; "
        "text, numbers, booleans or null.\n"
    )


def register_update(toolset: FunctionToolset, http: httpx.AsyncClient,
                    library: SharePointLibrary, register: RegisterConfig,
                    clock: Callable[[], datetime] | None = None, *,
                    download_transport: httpx.AsyncBaseTransport | None = None,
                    documents_folder: str | None = None) -> None:
    """Adds ``update_register`` and ``check_register`` to ``toolset``. Call
    only for an entry whose ``allow_upload`` is exactly ``true`` and that has a
    ``register``; ``documents_folder`` is the one the check reads, if any."""
    target = RegisterUpdate(http, library, register, clock,
                            download_transport=download_transport,
                            documents_folder=documents_folder)

    async def update_register(ctx: RunContext[Any],
                              rows: list[dict[str, str | int | float | bool | None]]
                              ) -> dict[str, Any]:
        return await target.update_in_run(getattr(ctx, "run_id", None), rows)

    update_register.__doc__ = describe(register)
    toolset.tool(update_register)

    async def check_register(ctx: RunContext[Any]) -> dict[str, Any]:
        """Check, before any review work, that the shared register can be
        updated: it is read and checked exactly as `update_register` reads
        it; nothing is written and no update of the run is used.

        Answers `ok: true` with `exists` (false: no file yet, the first
        update creates it) and `total_rows`. An `error` object means updates
        would fail now, for example `register_layout` (its hint says what to
        correct in the file), `documents_folder_not_found` or
        `folder_not_found`: report the code and the hint to the user and do
        not start the review. `graph_throttled` or `graph_unreachable`: try
        again later.
        """
        return await target.check()

    toolset.tool(check_register)
