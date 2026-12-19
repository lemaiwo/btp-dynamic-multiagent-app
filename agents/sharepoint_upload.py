"""``upload_workbook``: one new Excel workbook into the pinned upload folder.

The write side of ``builtin:sharepoint`` (:mod:`agents.sharepoint_tools`),
kept apart so that module stays a reader. The tool exists only when the
entry pins an ``upload_folder`` and says ``allow_upload: true``
(:func:`agents.sharepoint_views.upload_config`); otherwise it is not
registered at all.

**Scope is config, not a tool argument.** Site, library and folder are the
entry's pins; the model names only the file (a short name, checked against
:data:`NAME_RE`, to which the UTC time of the upload is appended) and its
sheets (``SheetSpec`` of ``agents/webchat/docgen.py``, written by the same
``build_xlsx`` the web chat uses). A new file only: Graph is asked to fail
rather than replace one of the same name (``conflictBehavior=fail``).

**Sent exactly once.** The upload is ONE ``PUT`` to Microsoft Graph through
the toolset's own authenticated client (destination or ``app_only``); it is
never repeated, not after a 429 and not after a 401 (both Graph auths send a
request again after a 401: here their retry is prepared, so a refused
credential is dropped for the next call, and never sent). No redirect is
followed, the body of an error status is never read. An outcome that may
have reached SharePoint (a 5xx, a redirect, a timeout or transport error
once the request was handed over, a 2xx that is not a drive item) is
``upload_outcome_unknown``: never reported as a success nor as a failure,
with the hint to check the folder first.

**At most ``MAX_RUN_UPLOADS`` (3) uploads per agent run** (pydantic-ai's
``ctx.run_id``; calls without one share one bucket): a chat user or text in a
document the agent read must not make it fill the team folder. The fourth is
``upload_budget``, refused before anything is built or sent. A success and an
``upload_outcome_unknown`` consume the budget; every other refusal does not
(nothing was stored). The table is per toolset, bounded (``MAX_RUN_BUDGETS``)
and an entry is dropped an hour after its last use, like the read budget of
``builtin:ariba``.

The ``httpx`` request lines name the folder (the folder read and the PUT):
both are kept out of the log by the filter of :mod:`agents.sharepoint_tools`,
installed again before each of the two requests (a logging setup may have
replaced it) with its context variable set and reset around each in the
uploading coroutine (:func:`agents.sharepoint_tools.quiet_request_lines`).
Every refusal is ``{"error": {code, message, hint?}}`` with a fixed text;
nothing Graph says reaches the model.
"""

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

from agents.outlook_tools import GRAPH_V1
from agents.sharepoint_tools import (
    _ADMIN,
    DRIVE_CACHE_TTL_SECONDS,
    SharePointLibrary,
    _status_refusal,
    quiet_request_lines,
)
from agents.sharepoint_views import site_host
from agents.sharepoint_workbook import Refused

__all__ = ["register_upload", "FolderUpload", "NAME_RE", "name_ok", "MAX_UPLOAD_BYTES",
           "MAX_RUN_UPLOADS", "ERROR_CODES", "upload_file_name", "utc_now"]

logger = logging.getLogger(__name__)

# The name the model gives the file; the time of the upload is appended.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}")
# Graph's simple upload takes up to 4 MB; a larger workbook is refused.
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
# The drive item Graph answers with is small; more is not read.
MAX_ANSWER_BYTES = 1024 * 1024
# The whole PUT, auth to the last byte of the answer.
UPLOAD_DEADLINE_SECONDS = 120.0
# How long the pinned folder's item id is trusted: as long as the library's.
FOLDER_CACHE_TTL_SECONDS = DRIVE_CACHE_TTL_SECONDS
# The only form of a folder item id that goes into a URL path; an id of
# dots only (a `.` or `..` path segment) is refused as well.
ITEM_ID_RE = re.compile(r"(?!\.+$)[A-Za-z0-9!._,-]{1,256}")
# What one agent run (pydantic-ai's `ctx.run_id`) may store.
MAX_RUN_UPLOADS = 3
MAX_RUN_BUDGETS = 256
RUN_BUDGET_SECONDS = 3600.0
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

UNKNOWN_HINT = "check the folder before trying again"

# Every code an upload answers with.
ERROR_CODES = frozenset({
    "invalid_name", "invalid_sheets", "too_large", "upload_budget",
    "site_not_found", "library_not_found", "folder_not_found", "name_taken",
    "graph_unauthorized", "graph_forbidden", "graph_throttled", "graph_error",
    "graph_unreachable", "destination_error", "token_failed", "upload_failed",
    "upload_outcome_unknown",
})


def _unknown(what: str = "workbook") -> Refused:
    """The outcome of an upload that may have reached SharePoint."""
    return Refused("upload_outcome_unknown",
                   f"it is not known whether the {what} reached SharePoint", UNKNOWN_HINT)


def _monotonic() -> float:
    """The clock of the folder cache (a seam: the event loop keeps its own)."""
    return time.monotonic()


def _no_folder() -> Refused:
    return Refused("folder_not_found", "the configured upload folder was not found", _ADMIN)


def name_ok(value: Any) -> bool:
    """Whether ``value`` is a file name the tool takes (no trailing space or dot)."""
    return isinstance(value, str) and NAME_RE.fullmatch(value) is not None \
        and not value.endswith((" ", "."))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def upload_file_name(name: str, now: datetime) -> str:
    return f"{name}_{now.astimezone(timezone.utc):%Y-%m-%d_%H%M%S}.xlsx"


class _SendOnce(httpx.Auth):
    """The client's own auth for exactly one request.

    The inner flow prepares the request (token, destination); once it has
    been handed to the transport, ``sent`` is true. The answer is given back
    to the inner flow so that it may drop a refused credential, but a second
    request it prepares is never sent.
    """

    requires_request_body = False
    requires_response_body = False

    def __init__(self, inner: httpx.Auth | None) -> None:
        self._inner = inner
        self.sent = False

    async def async_auth_flow(self, request):  # type: ignore[override]
        if self._inner is None:
            self.sent = True
            yield request
            return
        flow = self._inner.async_auth_flow(request)
        # A failure here (destination, token) is before anything was sent.
        prepared = await flow.__anext__()
        self.sent = True
        response = yield prepared
        try:
            await flow.asend(response)
        except StopAsyncIteration:
            pass
        except Exception as e:  # noqa: BLE001 - the answer stands; the class only
            logger.info("builtin:sharepoint: upload auth after the answer failed (%s)",
                        type(e).__name__)
        finally:
            await flow.aclose()


def _web_url(value: Any, host: str) -> str | None:
    """Graph's ``webUrl`` when it is https on the site's own host, else ``None``."""
    try:
        url = httpx.URL(value) if isinstance(value, str) else None
    except httpx.InvalidURL:
        url = None
    if url is None or url.scheme != "https" or (url.host or "").lower() != host \
            or url.userinfo or url.port not in (None, 443):
        return None
    return value


class FolderUpload:
    """What every upload into the pinned folder shares: the folder read, the
    one PUT (:class:`_SendOnce`), the mapping of its answer and of a failure,
    and the budget per run. A subclass names what it stores (``what``), its
    budget (:meth:`_max_run_uploads`, ``budget_message``) and which answers
    consume it (:meth:`_consumed`)."""

    what = "file"
    budget_message = "this run already stored its files; start a new run for more"

    def __init__(self, http: httpx.AsyncClient, library: SharePointLibrary,
                 folder: str) -> None:
        self._http = http
        self._library = library
        self._folder = folder
        self._host = site_host(library.site)
        # (deadline, item id) of the pinned folder.
        self._folder_item: tuple[float, str] | None = None
        # Per run: [uploads counted, last use]. An upload is counted when it
        # starts (so two calls at once cannot both pass) and given back when it
        # ends in an answer that stored nothing.
        self._budgets: OrderedDict[str, list[float]] = OrderedDict()

    def _max_run_uploads(self) -> int:
        raise NotImplementedError

    def _consumed(self, result: dict[str, Any]) -> bool:
        """Whether ``result`` may have stored something: a success or an
        unknown outcome."""
        error = result.get("error")
        return not isinstance(error, dict) or error.get("code") == "upload_outcome_unknown"

    def _unknown(self) -> Refused:
        return _unknown(self.what)

    def _budget(self, run_id: str | None) -> list[float]:
        """The run's ``[uploads, used_at]`` (a new one when unknown or idle
        longer than ``RUN_BUDGET_SECONDS``); the table stays bounded."""
        now = _monotonic()
        for key in [k for k, v in self._budgets.items() if now - v[1] > RUN_BUDGET_SECONDS]:
            del self._budgets[key]
        key = run_id if isinstance(run_id, str) else ""
        spent = self._budgets.get(key)
        if spent is None:
            spent = self._budgets[key] = [0, now]
        spent[1] = now
        self._budgets.move_to_end(key)
        while len(self._budgets) > MAX_RUN_BUDGETS:
            self._budgets.popitem(last=False)
        return spent

    async def _in_budget(self, run_id: str | None,
                         call: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        """``call()`` within the budget of the run ``run_id``."""
        spent = self._budget(run_id)
        if spent[0] >= self._max_run_uploads():
            return Refused("upload_budget", self.budget_message).as_error()
        spent[0] += 1
        stored = False
        try:
            result = await call()
            stored = self._consumed(result)
            return result
        except BaseException:
            # A cancellation may have sent the PUT: it stays counted.
            stored = True
            raise
        finally:
            if not stored:
                spent[0] -= 1

    async def _folder_id(self, drive: str) -> str:
        """The pinned folder's item id, read before any upload: a Graph upload
        by path creates missing folders, and this tool creates none. A read,
        under the library's read rules; its request line names the folder and
        is kept out of the log."""
        cached = self._folder_item
        if cached is not None and cached[0] > _monotonic():
            return cached[1]
        path = "/".join(quote(part, safe="") for part in self._folder.split("/"))
        # An empty folder is the library root (a register stored there).
        target = f"root:/{path}" if self._folder else "root"
        with quiet_request_lines():
            item = await self._library.get(
                "folder", f"/drives/{quote(drive, safe='!')}/{target}",
                **{"$select": "id,folder"})
        if not isinstance(item.get("folder"), dict):
            raise _no_folder()
        item_id = item.get("id")
        if not isinstance(item_id, str) or ITEM_ID_RE.fullmatch(item_id) is None:
            # Never the id: it is Graph's text.
            logger.warning("builtin:sharepoint: the upload folder's id is of another form")
            raise Refused("graph_error", "Microsoft Graph answered with a folder id this "
                          "tool does not use")
        self._folder_item = (_monotonic() + FOLDER_CACHE_TTL_SECONDS, item_id)
        return item_id

    async def _guarded(self, send: _SendOnce,
                       body: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        """``body()``, every failure an answer: a :class:`Refused` as it is, a
        destination or token failure by its code (or as an unknown outcome once
        the PUT was handed over), anything else by its class only."""
        from agents.client_credentials import ClientCredentialsError
        from agents.destination import DestinationError

        try:
            return await body()
        except Refused as refused:
            return refused.as_error()
        except DestinationError as e:
            if send.sent:
                return self._unknown().as_error()
            logger.warning("builtin:sharepoint: destination failed (%s)", type(e).__name__)
            return Refused("destination_error", "the BTP destination could not be used",
                           _ADMIN).as_error()
        except ClientCredentialsError:
            if send.sent:
                return self._unknown().as_error()
            logger.warning("builtin:sharepoint: no application token")
            return Refused("token_failed", "no application token could be obtained",
                           _ADMIN).as_error()
        except Exception as e:  # noqa: BLE001 - a tool answers, it does not raise
            # The class only: a frame or text may name the folder.
            logger.warning("builtin:sharepoint: upload failed (%s)", type(e).__name__)
            if send.sent:
                return self._unknown().as_error()
            return Refused("upload_failed",
                           f"the {self.what} could not be uploaded").as_error()

    async def _put(self, send: _SendOnce, drive: str, folder_id: str, file_name: str,
                   data: bytes, content_type: str) -> dict[str, Any]:
        """The one PUT of a new file. Answers the drive item, or raises a
        :class:`Refused`."""
        # The query is written as Graph documents it ('@' not encoded);
        # `DestinationAuth` keeps a request's query as it is.
        return await self._put_url(
            send,
            f"{GRAPH_V1}/drives/{quote(drive, safe='!')}/items/{folder_id}:"
            f"/{quote(file_name, safe='')}:/content"
            "?@microsoft.graph.conflictBehavior=fail",
            data, content_type)

    async def _put_url(self, send: _SendOnce, url: str, data: bytes, content_type: str,
                       headers: dict[str, str] | None = None,
                       refusal: Callable[[int], Refused] | None = None) -> dict[str, Any]:
        """One PUT of ``data`` to ``url``, sent once (:class:`_SendOnce`), no
        redirect followed, the body of an error status never read. An answer
        other than 200 / 201 is ``refusal(status)`` (default
        :meth:`_refusal`); a 2xx that is no drive item, a transport failure
        once the request left or the deadline is :meth:`_unknown`."""
        request = self._http.build_request(
            "PUT", url, content=data,
            headers={"Content-Type": content_type, **(headers or {})},
        )
        refuse = refusal or self._refusal
        deadline = asyncio.timeout(UPLOAD_DEADLINE_SECONDS)
        # The request line names the folder: httpx must not log it. Set and
        # reset in this coroutine, the filter installed again first.
        with quiet_request_lines():
            try:
                async with deadline:
                    response = await self._http.send(
                        request, auth=send, follow_redirects=False, stream=True)
                    try:
                        status = response.status_code
                        if status not in (200, 201):
                            # Never the body of such an answer.
                            raise refuse(status)
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body += chunk
                            if len(body) > MAX_ANSWER_BYTES:
                                logger.warning("builtin:sharepoint: upload answer over its cap")
                                raise self._unknown()
                    finally:
                        await response.aclose()
            except Refused:
                raise
            except (httpx.HTTPError, TimeoutError) as e:
                what = "deadline" if deadline.expired() else type(e).__name__
                if not send.sent:
                    logger.warning("builtin:sharepoint: upload not sent (%s)", what)
                    raise Refused("graph_unreachable", "Microsoft Graph could not be reached",
                                  "try again later") from None
                logger.warning("builtin:sharepoint: upload outcome unknown (%s)", what)
                raise self._unknown() from None
        try:
            item = json.loads(bytes(body))
        except ValueError:
            item = None
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            logger.warning("builtin:sharepoint: upload answered without a drive item")
            raise self._unknown()
        return item

    def _refusal(self, status: int) -> Refused:
        """What an answer other than 200 / 201 means. Status only."""
        if status == 409:
            return Refused("name_taken", "a file of that name is already in the folder",
                           "choose another name")
        if status == 404:
            # The folder went away since it was resolved: read it again next time.
            self._folder_item = None
            logger.warning("builtin:sharepoint: upload refused (HTTP 404)")
            return _no_folder()
        if status == 413:
            logger.warning("builtin:sharepoint: upload refused (HTTP 413)")
            return Refused("too_large", "Microsoft Graph refused the file as too large "
                           "(HTTP 413)")
        if 400 <= status < 500:
            logger.warning("builtin:sharepoint: upload refused (HTTP %d)", status)
            return _status_refusal("folder", status)
        # A redirect, another 2xx, a 5xx: it may have been written.
        logger.warning("builtin:sharepoint: upload outcome unknown (HTTP %d)", status)
        return self._unknown()

    def _stored_size(self, answer: dict[str, Any]) -> int | None:
        size = answer.get("size")
        return size if type(size) is int and size >= 0 else None


class WorkbookUpload(FolderUpload):
    """One entry's workbook upload: folder, library and the client to send with."""

    what = "workbook"
    budget_message = "this run already stored its workbooks; start a new run for more"

    def __init__(self, http: httpx.AsyncClient, library: SharePointLibrary, folder: str,
                 clock: Callable[[], datetime] | None = None) -> None:
        super().__init__(http, library, folder)
        self._clock = clock or utc_now

    def _max_run_uploads(self) -> int:
        return MAX_RUN_UPLOADS

    async def upload_in_run(self, run_id: str | None, name: Any, sheets: Any) -> dict[str, Any]:
        """:meth:`upload` within the budget of the run ``run_id``."""
        return await self._in_budget(run_id, lambda: self.upload(name, sheets))

    async def upload(self, name: Any, sheets: Any) -> dict[str, Any]:
        send = _SendOnce(self._http.auth)
        return await self._guarded(send, lambda: self._upload(send, name, sheets))

    async def _upload(self, send: _SendOnce, name: Any, sheets: Any) -> dict[str, Any]:
        from agents.webchat import docgen

        if not name_ok(name):
            raise Refused("invalid_name", "the name is not one this tool takes",
                          "1 to 80 letters, digits, spaces, _ . -; starting with a "
                          "letter or digit, not ending in a space or a dot")
        try:
            specs = TypeAdapter(list[docgen.SheetSpec]).validate_python(sheets)
        except ValidationError:
            raise Refused("invalid_sheets", "each sheet needs a name, columns and rows "
                          "of text, numbers, booleans or null") from None
        try:
            data = await asyncio.to_thread(docgen.build_xlsx, specs)
        except docgen.SheetError as e:
            # docgen's messages are fixed texts.
            raise Refused("invalid_sheets", str(e)) from None
        if len(data) > MAX_UPLOAD_BYTES:
            raise Refused("too_large", "the workbook is larger than 4 MB",
                          "write fewer rows or split it into several workbooks")
        drive = await self._library.drive_id()
        folder_id = await self._folder_id(drive)
        file_name = upload_file_name(name, self._clock())
        answer = await self._put(send, drive, folder_id, file_name, data, XLSX_TYPE)
        return {
            "file_name": file_name,
            "size": self._stored_size(answer),
            "web_url": _web_url(answer.get("webUrl"), self._host),
            "sheets": len(specs),
            "rows": sum(len(s.rows) for s in specs),
        }


def register_upload(
    toolset: FunctionToolset,
    http: httpx.AsyncClient,
    library: SharePointLibrary,
    folder: str,
    clock: Callable[[], datetime] | None = None,
    shelf: Any = None,
    *,
    register: Any = None,
    documents_folder: str | None = None,
    download_transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Adds ``upload_workbook`` to ``toolset``, and ``upload_document``
    (:mod:`agents.sharepoint_documents`) when the agent has a document
    ``shelf``. Call only for an entry whose ``allow_upload`` is exactly
    ``true``.

    With a ``register`` (:class:`agents.sharepoint_views.RegisterConfig`)
    the entry gets ``update_register`` (:mod:`agents.sharepoint_register`)
    INSTEAD of ``upload_workbook``: an agent that keeps one shared register
    must not go back to one file per run. Stored documents go to
    ``documents_folder`` when set, else to ``folder``. Without either key
    the tools are exactly those of before."""
    if register is not None:
        from agents.sharepoint_register import register_update

        register_update(toolset, http, library, register, clock,
                        download_transport=download_transport,
                        documents_folder=documents_folder)
    else:
        _register_workbook_upload(toolset, http, library, folder, clock)
    if shelf is not None:
        from agents.sharepoint_documents import register_documents

        register_documents(toolset, http, library, documents_folder or folder, shelf)


def _register_workbook_upload(toolset: FunctionToolset, http: httpx.AsyncClient,
                              library: SharePointLibrary, folder: str,
                              clock: Callable[[], datetime] | None) -> None:
    """Adds ``upload_workbook`` to ``toolset``."""
    from agents.webchat.docgen import SheetSpec

    target = WorkbookUpload(http, library, folder, clock)

    async def upload_workbook(ctx: RunContext[Any], name: str,
                              sheets: list[SheetSpec]) -> dict[str, Any]:
        """Save a new Excel workbook in the SharePoint folder an administrator
        configured.

        Creates a NEW file named `<name>_<UTC date and time>.xlsx`; it never
        replaces a file. Answers `file_name`, `size` (null when unknown) and
        `web_url` (null when unknown). An `error` object means the upload did
        not happen, EXCEPT the code `upload_outcome_unknown`: then it may have
        happened; do not upload again, tell the user to check the folder.
        Never repeat an upload by yourself. One run stores at most 3 workbooks
        (`upload_budget` beyond that).

        Args:
            name: The file's name without extension: 1 to 80 letters, digits,
                spaces, `_`, `.` or `-`, starting with a letter or digit and
                not ending in a space or a dot.
            sheets: The worksheets: each a name, its header row (`columns`)
                and its data rows.
        """
        return await target.upload_in_run(getattr(ctx, "run_id", None), name, sheets)

    toolset.tool(upload_workbook)
