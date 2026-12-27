"""The connector type ``sharepoint``: the signed-in user's SharePoint and
OneDrive files over Microsoft Graph, read without a card, as the contract of
``agents/connectors/files_contract.py`` says (names, argument rules, the site
rule, refusal texts, activity lines).

**The tools** (raw names; the turn prefixes the entry's slug):

* ``files_search(query, kind="all", limit=10)``: ONE ``POST /search/query``
  with one request of ``entityTypes: ["driveItem"]`` (files, folders, pages
  and news), ``from: 0``, ``size: limit``; with ``sites`` the query string
  is ``(<text>) (path:"<site>" OR ...)`` (the text's quotes and parentheses
  must be balanced: ``files_contract.check_search_text``; a hit without a
  usable drive or item id is counted in ``unreadable``). That clause only narrows what Graph
  returns: the barrier is the site rule applied here to every hit
  (``files_contract.site_allowed``; a hit outside is dropped and counted in
  ``filtered_out``). ``kind`` (``files`` / ``pages``) is applied to the hits
  as read. Graph's highlight markup (``<c0>``, ``<ddd/>``) is removed from the
  summaries by ``html_text`` in a worker thread.
* ``files_list_sites(query="", limit=20)``: with ``sites``, each listed site
  read (``GET /sites/{host}:/{path}``; one that cannot be read is counted in
  ``unreadable``) and kept when ``query`` is in its name or URL; without,
  ``GET /sites?search=<query or *>`` (an answer whose ``webUrl`` is not a
  site URL of the config's form is counted in ``unreadable``).
* ``files_list_folder(site=None, folder_id=None, limit=50, cursor=None)``:
  exactly one of ``site`` (its default library's root) or ``folder_id``; the
  folder must be a folder within ``sites``; its children in pages, Graph's
  ``@odata.nextLink`` kept in the turn as an opaque cursor ``c<n>``
  (:class:`Cursors`, at most :data:`MAX_CURSORS`, gone at turn end).
* ``files_read(file_id, start=0)``: the item read, then (:meth:`FilesTools.
  read_text`) its pre-authenticated download through
  ``graph_files_download`` (credential-free client, host rule), the type by
  content (``uploads.classify``, a PDF by ``ariba_pdf.is_pdf``), the text of
  Word, Excel and text files extracted by ``uploads`` in a worker thread, cut
  at ``uploads.MAX_TEXT_CHARS`` and answered in parts of
  ``files_contract.READ_PART``. The extracted texts of at most
  :data:`TEXT_CACHE` files are kept per turn (keyed by drive, item and eTag),
  so the next part does not download again.

**Seams.** A PDF goes to ``agents.connectors.graph_files_pdf``, imported at
the call: ``before_download(tools, run_ctx, found)`` when the
module has it (a refusal dict, or ``None``; may be async) for a ``.pdf`` name
before anything is downloaded, then ``await pdf_return(tools, run_ctx, found,
data)`` whose answer is returned as is. ``found`` is ``{id, drive, item,
name, size, web_url, start}``. Without that module a PDF is
``unsupported_type``. ``files_read_page`` (``graph_files_page``) and
``files_upload`` (``graph_files_upload``, only with ``allow_upload``) register
in :func:`toolset_for`.

**Not verified against a tenant**: the form of an Office document's
``webUrl``. The site rule reads its path; a ``/_layouts/15/Doc.aspx?sourcedoc=``
link is judged by the site path in front of ``/_layouts`` (the query is not
part of the compare), and that Graph always writes such a link below the
item's own site, never below the host's root, is assumed.

Everything a file, a site or Graph holds is data: names, summaries and text
reach the model only through ``bitbucket_tools._shown_text`` and every tool
description ends with ``files_contract.DATA_NOTE``. Nothing of it, and never a
download URL, reaches a log line or an error; refusals are fixed texts.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import re
from collections import OrderedDict
from typing import Any
from urllib.parse import quote, urlsplit

from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from agents.ariba_pdf import is_pdf
from agents.bitbucket_tools import _shown_text
from agents.connectors import files_contract as fc
from agents.connectors import graph_files_download as gfd
from agents.connectors.graph_http import GraphClient, GraphError
from agents.connectors.html_text import html_text
from agents.connectors.teams_contract import CURSOR_RULE, check_cursor
from agents.multipart_form import FormRefused
from agents.tool_results import result_chars
from agents.webchat import uploads

logger = logging.getLogger(__name__)

TYPE_NAME = "sharepoint"
PDF_MODULE = "agents.connectors.graph_files_pdf"
MAX_RESULT_CHARS = 60_000
MAX_CURSORS = 50
TEXT_CACHE = 3
NAME_MAX = 255
WEB_URL_MAX = 2048
_BIG = 50_000_000
READABLE_EXTENSIONS = frozenset({".docx", ".xlsx", ".pdf", *uploads.TEXT_EXTENSIONS})
ITEM_FIELDS = "id,name,size,file,folder,webUrl,eTag,@microsoft.graph.downloadUrl"
FOLDER_FIELDS = "id,name,folder,webUrl,parentReference"
CHILD_FIELDS = ("id,name,size,file,folder,webUrl,lastModifiedDateTime,lastModifiedBy,"
                "parentReference")
SITE_FIELDS = "id,displayName,webUrl"
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,7})?Z")
_SITE_ROOTS = ("sites", "teams", "personal")
ONE_PLACE_RULE = "give exactly one of site and folder_id"
START_RULE = "must be below text_chars"


# ---------------------------------------------------------------------------
# Reading Graph's answers (all of it data written by others)
# ---------------------------------------------------------------------------
def _seg(part: str) -> str:
    """One id part (already of ``FILE_ID_RE``'s form) as one path segment;
    ``!`` kept as Graph writes drive ids (``b!...``)."""
    return quote(part, safe="!")


def item_path(drive: str, item: str) -> str:
    return f"/drives/{_seg(drive)}/items/{_seg(item)}"


def compound(drive: Any, item: Any) -> str | None:
    """``<drive>:<item>`` when both parts are of ``FILE_ID_RE``'s form."""
    if not isinstance(drive, str) or not isinstance(item, str):
        return None
    value = f"{drive}:{item}"
    return value if fc.FILE_ID_RE.fullmatch(value) else None


def one_line(value: Any, limit: int = NAME_MAX) -> str:
    """Text from Graph on one line (whitespace folded), filtered by character
    and cut to ``limit`` (``bitbucket_tools._shown_text``)."""
    return _shown_text(" ".join(value.split()) if isinstance(value, str) else "", limit)


def _time(value: Any) -> str | None:
    return value if isinstance(value, str) and _ISO.fullmatch(value) else None


def _size(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def web_url(value: Any) -> str | None:
    """An item's ``webUrl`` as handed to the model: only an https SharePoint
    URL (``files_contract.split_sharepoint_url``) of at most
    :data:`WEB_URL_MAX` characters."""
    if not isinstance(value, str) or len(value) > WEB_URL_MAX:
        return None
    return value if fc.split_sharepoint_url(value) is not None else None


def site_of(value: Any) -> str | None:
    """The site an item's ``webUrl`` lies in: ``https://<host>/<sites|teams|
    personal>/<name>``, else the host's root site."""
    if web_url(value) is None:
        return None
    parts = urlsplit(value)
    host = parts.netloc.lower()
    segments = parts.path.split("/")
    if len(segments) >= 3 and segments[1].lower() in _SITE_ROOTS and segments[2]:
        return f"https://{host}/{segments[1]}/{segments[2]}"
    return f"https://{host}"


def _modified_by(node: dict[str, Any]) -> str:
    by = node.get("lastModifiedBy")
    user = by.get("user") if isinstance(by, dict) else None
    return one_line(user.get("displayName") if isinstance(user, dict) else None)


def _drive_of(node: dict[str, Any]) -> Any:
    parent = node.get("parentReference")
    return parent.get("driveId") if isinstance(parent, dict) else None


def _name(node: dict[str, Any]) -> str:
    value = node.get("name")
    return value if isinstance(value, str) else ""


def kind_of(node: dict[str, Any]) -> str:
    """``folder``, ``page`` (a ``.aspx`` item: a site page or news post) or
    ``file``."""
    if isinstance(node.get("folder"), dict):
        return "folder"
    if _name(node).lower().endswith(".aspx"):
        return "page"
    return "file"


def site_path(site: str) -> str | None:
    """The Graph path of a site URL of the config's form: ``/sites/{host}``
    or ``/sites/{host}:/sites/{name}``."""
    if not fc.is_site_url(site):
        return None
    parts = urlsplit(site)
    if not parts.path:
        return f"/sites/{parts.netloc}"
    return f"/sites/{parts.netloc}:{quote(parts.path, safe='/')}"


def _clean_summaries(values: list[Any]) -> list[str]:
    """Search summaries without Graph's highlight markup, one line, cut
    (CPU work: in a worker thread)."""
    out = []
    for value in values:
        text = html_text(value, 10_000) if isinstance(value, str) and value else ""
        out.append(one_line(text, fc.SUMMARY_MAX))
    return out


def _hits(data: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for answer in data.get("value") or []:
        containers = answer.get("hitsContainers") if isinstance(answer, dict) else None
        for container in containers if isinstance(containers, list) else []:
            hits = container.get("hits") if isinstance(container, dict) else None
            for hit in hits if isinstance(hits, list) else []:
                if isinstance(hit, dict) and isinstance(hit.get("resource"), dict):
                    found.append(hit)
    return found


def too_large(result: dict[str, Any]) -> bool:
    """Whether a tool answer is over :data:`MAX_RESULT_CHARS` as the model
    receives it (``tool_results.result_chars``); such an answer is refused."""
    return result_chars(result) > MAX_RESULT_CHARS


def _extract(name: str, data: bytes) -> tuple[str, str, bool]:
    """``(media_type, text, cut)`` of a Word, Excel or text file through the
    web chat's guarded readers (CPU work on an untrusted file: in a worker
    thread). ``FormRefused`` for anything else."""
    media = uploads.classify(name, "", data)
    if media in uploads.BINARY_TYPES:
        raise FormRefused(415, uploads.MSG_TYPE_NOT_ALLOWED)
    if media == uploads.DOCX:
        text = uploads.extract_docx(data)
    elif media == uploads.XLSX:
        text = uploads.extract_xlsx(data)
    else:
        text = uploads.decode_text(data)
    shown = _shown_text(text, _BIG, lines=True)
    limit = uploads.MAX_TEXT_CHARS
    return media, shown[:limit], len(shown) > limit


def _pdf_module() -> Any:
    """``graph_files_pdf``, or ``None`` when it cannot be imported (a PDF is
    then ``unsupported_type``)."""
    try:
        return importlib.import_module(PDF_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name != PDF_MODULE:
            logger.warning("connector files: the PDF reader could not be loaded (%s)",
                           type(exc).__name__)
        return None
    except ImportError as exc:
        logger.warning("connector files: the PDF reader could not be loaded (%s)",
                       type(exc).__name__)
        return None


# ---------------------------------------------------------------------------
# Cursors of one turn
# ---------------------------------------------------------------------------
class Cursors:
    """Graph's ``@odata.nextLink`` of a listing behind an opaque ``c<n>``,
    for this turn only; at most :data:`MAX_CURSORS`, the oldest dropped. A
    cursor serves only the listing (``key``) it was made for."""

    def __init__(self) -> None:
        self._links: OrderedDict[str, tuple[Any, str, Any]] = OrderedDict()
        self._count = 0

    def add(self, key: Any, link: Any, state: Any) -> str | None:
        if not isinstance(link, str) or not link or self._count >= 9999:
            return None
        self._count += 1
        cursor = f"c{self._count}"
        self._links[cursor] = (key, link, state)
        while len(self._links) > MAX_CURSORS:
            self._links.popitem(last=False)
        return cursor

    def take(self, cursor: str, key: Any) -> tuple[str, Any] | None:
        entry = self._links.get(cursor)
        if entry is None or entry[0] != key:
            return None
        return entry[1], entry[2]


# ---------------------------------------------------------------------------
# The tools of one turn
# ---------------------------------------------------------------------------
class FilesTools:
    """The read tools of one entry for one turn (``turn.TurnContext``)."""

    def __init__(self, client: GraphClient, ctx: Any) -> None:
        self.client = client
        self.ctx = ctx
        self.cursors = Cursors()
        self._texts: OrderedDict[tuple[str, str, str], tuple[str, str, bool]] = OrderedDict()

    def _sites(self) -> list[str]:
        sites = self.ctx.config.get("sites") if isinstance(self.ctx.config, dict) else None
        return list(sites) if isinstance(sites, list) else []

    # -- files_search -----------------------------------------------------
    async def files_search(self, query: str, kind: str = "all",
                           limit: int = fc.SEARCH_LIMIT_DEFAULT) -> dict[str, Any]:
        try:
            text = fc.check_search_text(query)
            kind = fc.check_kind(kind)
            limit = fc.check_limit(limit, fc.SEARCH_LIMIT_MAX)
        except fc.ArgumentError as exc:
            return exc.as_error()
        sites = self._sites()
        query_string = text
        if sites:
            # The text in its own group, so its OR cannot join the site clause.
            query_string = (f"({text}) ("
                            + " OR ".join(f'path:"{site}"' for site in sites) + ")")
        body = {"requests": [{"entityTypes": ["driveItem"],
                              "query": {"queryString": query_string},
                              "from": 0, "size": limit}]}
        try:
            data = await self.client.read("/search/query", method="POST", body=body)
        except GraphError as exc:
            return fc.error(exc.code)
        hits = _hits(data)
        summaries = await asyncio.to_thread(_clean_summaries, [h.get("summary") for h in hits])
        results: list[dict[str, Any]] = []
        filtered = unreadable = 0
        for hit, summary in zip(hits, summaries):
            node = hit["resource"]
            file_id = compound(_drive_of(node), node.get("id"))
            if file_id is None:
                unreadable += 1  # no drive id (or ids of another form): no id to hand out
                continue
            raw_web = node.get("webUrl")
            if not fc.site_allowed(raw_web, sites):
                filtered += 1
                continue
            found_kind = kind_of(node)
            if (kind == "files" and found_kind == "page") or (
                    kind == "pages" and found_kind != "page"):
                continue
            results.append({
                "id": file_id, "kind": found_kind, "name": one_line(node.get("name")),
                "site": site_of(raw_web), "web_url": web_url(raw_web),
                "modified": _time(node.get("lastModifiedDateTime")),
                "modified_by": _modified_by(node), "size": _size(node.get("size")),
                "summary": summary,
            })
        result = {"results": results[:limit], "filtered_out": filtered,
                  "unreadable": unreadable}
        return fc.error("result_too_large") if too_large(result) else result

    # -- files_list_sites -------------------------------------------------
    async def files_list_sites(self, query: str = "",
                               limit: int = fc.SITES_LIMIT_DEFAULT) -> dict[str, Any]:
        try:
            text = fc.check_query(query, required=False)
            limit = fc.check_limit(limit, fc.SITES_LIMIT_MAX)
        except fc.ArgumentError as exc:
            return exc.as_error()
        sites = self._sites()
        out: list[dict[str, str]] = []
        unreadable = 0
        if sites:
            needle = text.casefold()
            for site in sites:
                path = site_path(site)
                if path is None:
                    unreadable += 1
                    continue
                try:
                    data = await self.client.read(path, params={"$select": SITE_FIELDS})
                except GraphError as exc:
                    if exc.code in ("not_found", "forbidden"):
                        unreadable += 1
                        continue
                    return fc.error(exc.code)
                name = one_line(data.get("displayName"))
                if needle and needle not in name.casefold() and needle not in site.casefold():
                    continue
                out.append({"site": site, "name": name})
        else:
            try:
                data = await self.client.read("/sites", params={"search": text or "*",
                                                                "$select": SITE_FIELDS})
            except GraphError as exc:
                return fc.error(exc.code)
            found = data.get("value")
            for node in found if isinstance(found, list) else []:
                url = node.get("webUrl") if isinstance(node, dict) else None
                if not fc.is_site_url(url):
                    unreadable += 1
                    continue
                out.append({"site": url, "name": one_line(node.get("displayName"))})
        result = {"sites": out[:limit], "unreadable": unreadable}
        return fc.error("result_too_large") if too_large(result) else result

    # -- files_list_folder ------------------------------------------------
    async def files_list_folder(self, site: str | None = None, folder_id: str | None = None,
                                limit: int = fc.FOLDER_LIMIT_DEFAULT,
                                cursor: str | None = None) -> dict[str, Any]:
        try:
            limit = fc.check_limit(limit, fc.FOLDER_LIMIT_MAX)
            cursor = check_cursor(cursor)
            if (site is None) == (folder_id is None):
                raise fc.ArgumentError("site", ONE_PLACE_RULE)
            if site is not None:
                fc.check_site_url(site)
                key: tuple[str, str] = ("site", site)
            else:
                drive, item = fc.parse_file_id(folder_id, "folder_id")
                key = ("folder", folder_id)
        except fc.ArgumentError as exc:
            return exc.as_error()
        sites = self._sites()
        if site is not None and not fc.site_allowed(site, sites):
            return fc.error("site_not_allowed")
        if cursor is not None:
            taken = self.cursors.take(cursor, key)
            if taken is None:
                return fc.error("invalid_argument", argument="cursor", rule=CURSOR_RULE)
            link, (folder, folder_drive) = taken
            try:
                data = await self.client.next_page(link)
            except GraphError as exc:
                return fc.error(exc.code)
        else:
            if site is not None:
                # /sites/{host}:/sites/{name}:/drive/root, or the root site's.
                sep = ":/" if urlsplit(site).path else "/"
                path = f"{site_path(site)}{sep}drive/root"
            else:
                path = item_path(drive, item)
            try:
                node = await self.client.read(path, params={"$select": FOLDER_FIELDS})
            except GraphError as exc:
                return fc.error(exc.code)
            if not isinstance(node.get("folder"), dict):
                return fc.error("not_a_folder")
            if not fc.site_allowed(node.get("webUrl"), sites):
                return fc.error("site_not_allowed")
            folder_drive = _drive_of(node) if site is not None else drive
            folder_id_out = compound(folder_drive, node.get("id"))
            if folder_id_out is None:
                return fc.error("provider_error")
            folder = {"id": folder_id_out, "name": one_line(node.get("name")),
                      "web_url": web_url(node.get("webUrl"))}
            folder_item = folder_id_out.split(":", 1)[1]
            try:
                data = await self.client.read(
                    f"{item_path(folder_drive, folder_item)}/children",
                    params={"$top": str(limit), "$select": CHILD_FIELDS})
            except GraphError as exc:
                return fc.error(exc.code)
        items: list[dict[str, Any]] = []
        found = data.get("value")
        for node in found if isinstance(found, list) else []:
            if not isinstance(node, dict):
                continue
            child_id = compound(_drive_of(node) or folder_drive, node.get("id"))
            if child_id is None or not fc.site_allowed(node.get("webUrl"), sites):
                continue
            items.append({"id": child_id, "name": one_line(node.get("name")),
                          "kind": kind_of(node), "size": _size(node.get("size")),
                          "modified": _time(node.get("lastModifiedDateTime")),
                          "modified_by": _modified_by(node),
                          "web_url": web_url(node.get("webUrl"))})
        next_cursor = self.cursors.add(key, data.get("@odata.nextLink"), (folder, folder_drive))
        result = {"folder": folder, "items": items[:limit], "next_cursor": next_cursor}
        return fc.error("result_too_large") if too_large(result) else result

    # -- files_read -------------------------------------------------------
    async def files_read(self, ctx: RunContext[Any], file_id: str,
                         start: int = 0) -> Any:
        try:
            drive, item = fc.parse_file_id(file_id, "file_id")
            start = fc.check_start(start)
        except fc.ArgumentError as exc:
            return exc.as_error()
        read = await self.read_text(ctx, file_id, drive, item, start)
        if not isinstance(read, tuple):
            return read  # a refusal, or the PDF reader's answer
        found, media, text, cut = read
        if start and start >= len(text):
            return fc.error("invalid_argument", argument="start", rule=START_RULE)
        end = start + fc.READ_PART
        result = {"id": file_id, "name": found["name"], "media_type": media,
                  "size": found["size"], "web_url": found["web_url"],
                  "text": text[start:end], "text_chars": len(text), "start": start,
                  "next_start": end if end < len(text) else None, "cut": cut}
        return fc.error("result_too_large") if too_large(result) else result

    async def read_text(self, ctx: Any, file_id: str, drive: str, item: str,
                        start: int) -> Any:
        """``(found, media_type, text, cut)`` of a Word, Excel or text file, or
        the answer to return as is (a refusal, or a PDF reader's answer)."""
        try:
            node = await self.client.read(item_path(drive, item),
                                          params={"$select": ITEM_FIELDS})
        except GraphError as exc:
            return fc.error(exc.code)
        if isinstance(node.get("folder"), dict) or not isinstance(node.get("file"), dict):
            return fc.error("not_a_file")
        raw_web = node.get("webUrl")
        if not fc.site_allowed(raw_web, self._sites()):
            return fc.error("site_not_allowed")
        name = _name(node)
        if kind_of(node) == "page":
            return fc.page_error()
        size = _size(node.get("size"))
        if size is not None and size > fc.READ_MAX_BYTES:
            return fc.error("file_too_large")
        extension = fc.file_extension(name)
        if extension not in READABLE_EXTENSIONS:
            return fc.error("unsupported_type")
        found = {"id": file_id, "drive": drive, "item": item, "name": one_line(name),
                 "size": size, "web_url": web_url(raw_web), "start": start}
        etag = node.get("eTag")
        key = (drive, item, etag) if isinstance(etag, str) and etag else None
        if key is not None and key in self._texts:
            self._texts.move_to_end(key)
            media, text, cut = self._texts[key]
            return found, media, text, cut
        pdf = None
        if extension == ".pdf":
            pdf = _pdf_module()
            if pdf is None:
                return fc.error("unsupported_type")
            before = getattr(pdf, "before_download", None)
            if before is not None:
                refused = before(self, ctx, found)
                if inspect.isawaitable(refused):
                    refused = await refused
                if refused is not None:
                    return refused
        try:
            data = await gfd.download(node.get("@microsoft.graph.downloadUrl"),
                                      web_url=raw_web, cap=fc.READ_MAX_BYTES)
        except gfd.DownloadError as exc:
            return fc.error(exc.code)
        if is_pdf(data):
            pdf = pdf or _pdf_module()
            if pdf is None:
                return fc.error("unsupported_type")
            return await pdf.pdf_return(self, ctx, found, data)
        try:
            media, text, cut = await asyncio.to_thread(_extract, name, data)
        except FormRefused as refused:
            if refused.detail == uploads.MSG_OFFICE_TOO_LARGE:
                return fc.error("file_too_large")
            return fc.error("unsupported_type")
        except Exception as exc:  # noqa: BLE001 - one code, the class in the log
            logger.warning("connector files: a file could not be read (%s)",
                           type(exc).__name__)
            return fc.error("unsupported_type")
        if key is not None:
            self._texts[key] = (media, text, cut)
            while len(self._texts) > TEXT_CACHE:
                self._texts.popitem(last=False)
        return found, media, text, cut


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
_DESCRIPTIONS = {
    fc.SEARCH: ("Search the SharePoint and OneDrive files the user can open: query (words, "
                "at most 200 characters); kind all, files (no pages) or pages; limit 1-25. "
                "Answers ids, names, sites, links, times and short summaries; read a file "
                "with files_read. Quotes and parentheses in query must be balanced. "
                "filtered_out counts hits outside the sites this connector may reach, "
                "unreadable hits that could not be identified."),
    fc.LIST_SITES: ("List the SharePoint sites this connector may reach, optionally those "
                    "whose name holds query; limit 1-50. unreadable counts sites that could "
                    "not be read."),
    fc.LIST_FOLDER: ("List a folder: give exactly one of site (a site URL from "
                     "files_list_sites: its document library) or folder_id (an id of a "
                     "folder from another files tool); limit 1-50; next_cursor, when not "
                     "null, reads the next page with the same site or folder_id."),
    fc.READ: ("Read a Word, Excel or text file by its id as text, in parts of 20,000 "
              "characters from start (next_start: the start of the next part, null at the "
              "end; cut: the file holds more text than is passed on). A PDF of at most 20 "
              "pages is handed to you whole (start must be 0; at most 6 documents per run). "
              "Pages (use files_read_page), images, presentations and other types cannot be "
              "read here."),
}


def _tool(method: Any, name: str, *, takes_ctx: bool = False) -> Tool:
    return Tool(method, name=name, description=_DESCRIPTIONS[name] + " " + fc.DATA_NOTE,
                takes_ctx=takes_ctx)


def toolset_for(client: GraphClient, ctx: Any) -> FunctionToolset:
    files = FilesTools(client, ctx)
    tools = [_tool(files.files_search, fc.SEARCH),
             _tool(files.files_list_sites, fc.LIST_SITES),
             _tool(files.files_list_folder, fc.LIST_FOLDER),
             _tool(files.files_read, fc.READ, takes_ctx=True)]
    tools.append(importlib.import_module("agents.connectors.graph_files_page").page_tool(files))
    tools += importlib.import_module("agents.connectors.graph_files_upload").tools_for(files)
    return FunctionToolset(tools)


def build_toolset(ctx: Any) -> FunctionToolset:
    """The entry's toolset for one turn; its Graph client closes with the
    turn."""
    client = GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    ctx.on_close(client.aclose)
    return toolset_for(client, ctx)


__all__ = ["Cursors", "FilesTools", "MAX_CURSORS", "READABLE_EXTENSIONS", "TEXT_CACHE",
           "build_toolset", "compound", "item_path", "kind_of", "one_line", "site_of",
           "site_path",
           "toolset_for", "too_large", "web_url"]
