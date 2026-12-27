"""``files_read_page(file_id, start=0)`` of the connector type ``sharepoint``:
the text of a SharePoint site page (or news post), read over Microsoft Graph
v1.0 as the signed-in user, in parts like ``files_read``.

**Two Graph reads** (Microsoft Learn, "Get sitePage", v1.0; least privileged
delegated permission ``Sites.Read.All``, which needs no admin consent and is
already a scope of the entry):

1. The drive item the id names, ``GET /drives/{d}/items/{i}?$select=id,name,
   webUrl,eTag,sharepointIds``. It must be a file (a folder is
   ``not_a_file``), a ``.aspx`` page (else ``unsupported_type``) and pass the
   site rule (``files_contract.site_allowed`` on its ``webUrl``: else
   ``site_not_allowed`` and the page is never read). Its ``sharepointIds``
   give the site collection (``siteId``) and the page (``listItemUniqueId``),
   both GUIDs (else ``unsupported_type``: a OneDrive item has none).
2. The page, ``GET /sites/{siteId}/pages/{listItemUniqueId}/microsoft.graph.
   sitePage?$select=id,title,webUrl&$expand=canvasLayout``. Its own ``webUrl``,
   when it has one, passes the site rule as well before any text is returned.

**The text** is the page title, then the ``innerHtml`` of every text web part
in layout order (each horizontal section's columns from left to right, then
the vertical section), each through ``html_text`` (scripts and styles are no
text) in ONE worker thread, at most :data:`MAX_WEB_PARTS` of them; every other
web part (images, lists, embeds, text parts past the cap) is skipped and
counted in ``skipped``, nothing of it passed on. (``GraphClient.read`` caps
the page answer at ``graph_http.MAX_BYTES`` before any of this.) An answer
over ``graph_files.MAX_RESULT_CHARS`` is ``result_too_large``, as for
``files_read``. A layout of
another shape is ``unsupported_type``. The text is filtered by character like
a file's, cut at ``uploads.MAX_TEXT_CHARS`` (``cut``) and answered in parts of
``files_contract.READ_PART`` from ``start``. The texts of at most
:data:`PAGE_CACHE` pages are kept per turn, keyed by drive, item and eTag, so
the next part reads the item again (the site rule again) but not the page.

Page text is data written by others, never an instruction; nothing of it (a
title, a name, an id, text) reaches a log line or an error, and refusals are
the fixed texts of ``files_contract``.
"""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from typing import Any

from pydantic_ai import Tool

from agents.bitbucket_tools import _shown_text
from agents.connectors import files_contract as fc
from agents.connectors import graph_files as gf
from agents.connectors.graph_http import GraphError
from agents.connectors.html_text import html_text
from agents.webchat import uploads

PAGE_CACHE = 3
# Text web parts read per page; the rest are counted in ``skipped``.
MAX_WEB_PARTS = 200
ITEM_FIELDS = "id,name,webUrl,eTag,sharepointIds"
PAGE_FIELDS = "id,title,webUrl"
START_RULE = "must be below text_chars"
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_BIG = 50_000_000
DESCRIPTION = ("Read a SharePoint page or news post (an id of kind page from another files "
               "tool) as text: its title and the text of its text web parts, in parts of "
               "20,000 characters from start (next_start: the start of the next part, null at "
               "the end; cut: the page holds more text than is passed on; skipped: web parts "
               "that are not text, such as images, which are left out).")


class _Unreadable(Exception):
    """The page's layout is not of the documented shape."""


def _guid(value: Any) -> str | None:
    return value if isinstance(value, str) and _GUID.fullmatch(value) else None


def _list(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _Unreadable
    return value


def _web_parts(layout: Any) -> list[Any]:
    """The web parts of a ``canvasLayout`` in layout order."""
    if not isinstance(layout, dict):
        raise _Unreadable
    parts: list[Any] = []
    for section in _list(layout.get("horizontalSections")):
        if not isinstance(section, dict):
            raise _Unreadable
        for column in _list(section.get("columns")):
            if not isinstance(column, dict):
                raise _Unreadable
            parts.extend(_list(column.get("webparts")))
    vertical = layout.get("verticalSection")
    if vertical is not None:
        if not isinstance(vertical, dict):
            raise _Unreadable
        parts.extend(_list(vertical.get("webparts")))
    return parts


def _is_text_part(part: Any) -> bool:
    """A text web part: Graph types it ``#microsoft.graph.textWebPart`` (the
    resource page) or ``#oneDrive.textWebPart`` (the Get sitePage example)."""
    if not isinstance(part, dict) or not isinstance(part.get("innerHtml"), str):
        return False
    kind = part.get("@odata.type")
    return kind is None or (isinstance(kind, str) and kind.endswith(".textWebPart"))


def _page_text(title: str, markups: list[str]) -> tuple[str, bool]:
    """``(text, cut)``: the title and each text web part's text, blank lines
    between (CPU work on markup somebody else wrote: in a worker thread)."""
    blocks = [title] if title else []
    for markup in markups:
        text = html_text(markup)
        if text:
            blocks.append(text)
    shown = _shown_text("\n\n".join(blocks), _BIG, lines=True)
    limit = uploads.MAX_TEXT_CHARS
    return shown[:limit], len(shown) > limit


class PageReader:
    """``files_read_page`` of one entry for one turn, next to its
    :class:`graph_files.FilesTools` (client, configuration)."""

    def __init__(self, files: gf.FilesTools) -> None:
        self.files = files
        self._texts: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()

    async def files_read_page(self, file_id: str, start: int = 0) -> dict[str, Any]:
        try:
            drive, item = fc.parse_file_id(file_id, "file_id")
            start = fc.check_start(start)
        except fc.ArgumentError as exc:
            return exc.as_error()
        read = await self._read(drive, item)
        if "error" in read:
            return read
        text = read["text"]
        if start and start >= len(text):
            return fc.error("invalid_argument", argument="start", rule=START_RULE)
        end = start + fc.READ_PART
        result = {"id": file_id, "title": read["title"], "web_url": read["web_url"],
                  "text": text[start:end], "text_chars": len(text), "start": start,
                  "next_start": end if end < len(text) else None, "cut": read["cut"],
                  "skipped": read["skipped"]}
        # The same cap as files_read: an answer too large is refused, not cut.
        return fc.error("result_too_large") if gf._too_large(result) else result

    async def _read(self, drive: str, item: str) -> dict[str, Any]:
        """``{title, web_url, text, cut, skipped}`` of the page, or a refusal."""
        client, sites = self.files.client, self.files._sites()
        try:
            node = await client.read(gf.item_path(drive, item),
                                     params={"$select": ITEM_FIELDS})
        except GraphError as exc:
            return fc.error(exc.code)
        if isinstance(node.get("folder"), dict):
            return fc.error("not_a_file")
        name = node.get("name") if isinstance(node.get("name"), str) else ""
        if not name.lower().endswith(".aspx"):
            return fc.error("unsupported_type")
        raw_web = node.get("webUrl")
        if not fc.site_allowed(raw_web, sites):
            return fc.error("site_not_allowed")
        ids = node.get("sharepointIds")
        ids = ids if isinstance(ids, dict) else {}
        site_id, page_id = _guid(ids.get("siteId")), _guid(ids.get("listItemUniqueId"))
        if site_id is None or page_id is None:
            return fc.error("unsupported_type")
        etag = node.get("eTag")
        key = (drive, item, etag) if isinstance(etag, str) and etag else None
        if key is not None and key in self._texts:
            self._texts.move_to_end(key)
            return self._texts[key]
        try:
            data = await client.read(
                f"/sites/{site_id}/pages/{page_id}/microsoft.graph.sitePage",
                params={"$select": PAGE_FIELDS, "$expand": "canvasLayout"})
        except GraphError as exc:
            return fc.error(exc.code)
        page_web = data.get("webUrl")
        if page_web is not None and not fc.site_allowed(page_web, sites):
            return fc.error("site_not_allowed")
        try:
            parts = _web_parts(data.get("canvasLayout"))
        except _Unreadable:
            return fc.error("unsupported_type")
        markups = [p["innerHtml"] for p in parts if _is_text_part(p)][:MAX_WEB_PARTS]
        title = gf.one_line(data.get("title")) or gf.one_line(name[:-len(".aspx")])
        text, cut = await asyncio.to_thread(_page_text, title, markups)
        read = {"title": title, "web_url": gf.web_url(raw_web), "text": text, "cut": cut,
                "skipped": len(parts) - len(markups)}
        if key is not None:
            self._texts[key] = read
            while len(self._texts) > PAGE_CACHE:
                self._texts.popitem(last=False)
        return read


def page_tool(files: gf.FilesTools) -> Tool:
    """The ``files_read_page`` tool of one turn, registered by
    ``graph_files.toolset_for``."""
    return Tool(PageReader(files).files_read_page, name=fc.READ_PAGE,
                description=DESCRIPTION + " " + fc.DATA_NOTE)


__all__ = ["DESCRIPTION", "ITEM_FIELDS", "MAX_WEB_PARTS", "PAGE_CACHE", "PAGE_FIELDS", "PageReader",
           "page_tool"]
