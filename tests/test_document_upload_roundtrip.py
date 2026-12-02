"""Across the seam: ``builtin:ariba``'s ``read_document`` shelves a PDF and
``builtin:sharepoint``'s ``upload_document`` stores exactly those bytes, under
the name ``document_file_name`` gives; and the two tools take the same ids.

The two toolsets are built with their factories' test seams (a scripted
Ariba, a Graph ``httpx.MockTransport``) on ONE shared shelf, as the registry
hands it to both (``context["document_shelf"]``); the registry wiring itself
is pinned in ``tests/test_document_shelf_registry.py``.

Run:  python -m pytest tests/test_document_upload_roundtrip.py
"""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from pydantic_ai import ToolReturn

from agents import ariba_tools
from agents import sharepoint_documents as documents
from agents.ariba_tools import ariba_toolset, opaque_document_id
from agents.document_shelf import DocumentShelf
from agents.sharepoint_tools import sharepoint_toolset
from tests.ariba_helpers import (
    ATT_ALPHA,
    EVENT,
    SUPPLIER_A,
    FakeResolver,
    FakeTime,
    standard,
)
from tests.ariba_pdf_helpers import signed_pdf
from tests.sharepoint_helpers import SITE

DOWNLOAD = f"/events/{EVENT}/supplierBids/{SUPPLIER_A}/attachments/{ATT_ALPHA}/content"
ALPHA_DOC = opaque_document_id(EVENT, SUPPLIER_A, "1000000001", "RQAATTACH", ATT_ALPHA)
FOLDER = "Offers"


class Graph:
    def __init__(self) -> None:
        self.puts: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/sites/example.sharepoint.com:/sites/planning":
            return httpx.Response(200, json={"id": "example.sharepoint.com,g1,g2"})
        if path == "/v1.0/sites/example.sharepoint.com,g1,g2/drives":
            return httpx.Response(200, json={"value": [{"id": "b!drive1", "name": "Documents"}]})
        if path == f"/v1.0/drives/b!drive1/root:/{FOLDER}":
            return httpx.Response(200, json={"id": "F1", "folder": {}})
        if request.method == "PUT":
            self.puts.append(request)
            return httpx.Response(201, json={"name": "x.pdf", "size": len(request.content)})
        return httpx.Response(404)


async def _call(toolset, name, **kwargs):
    tool = toolset.tools[name]
    return await tool.function(SimpleNamespace(run_id="run-1"), **kwargs)


async def test_the_pdf_read_from_ariba_is_the_pdf_stored_in_sharepoint():
    pdf = signed_pdf()
    shelf = DocumentShelf()
    clock = FakeTime()
    fake = standard().on(DOWNLOAD, lambda r: httpx.Response(
        200, content=pdf, headers={"content-type": "application/pdf"}))
    ariba = ariba_toolset({"destination": "ARIBA"}, auth_mode="destination",
                          resolver=FakeResolver(), transport=fake.transport(),
                          sleep=clock.sleep, clock=clock.clock,
                          wall=lambda: 1_790_000_100, shelf=shelf)
    graph = Graph()
    sharepoint = sharepoint_toolset(
        {"site": SITE, "library": "Documents", "upload_folder": FOLDER,
         "allow_upload": True, "destination": "GRAPH"},
        http=httpx.AsyncClient(base_url="https://graph.microsoft.com",
                               transport=httpx.MockTransport(graph.handler)),
        shelf=shelf)

    read = await _call(ariba, "read_document", event_id=EVENT, supplier=SUPPLIER_A,
                       document_id=ALPHA_DOC)
    assert isinstance(read, ToolReturn)
    out = await _call(sharepoint, "upload_document", event_id=EVENT, supplier=SUPPLIER_A,
                      document_id=ALPHA_DOC)
    assert out["stored"] is True

    expected = documents.document_file_name(shelf.get(EVENT, SUPPLIER_A, ALPHA_DOC))
    assert out["file_name"] == expected
    [put] = graph.puts
    assert put.content == pdf
    assert put.headers["content-type"] == "application/pdf"
    assert put.url.raw_path.decode().startswith(
        f"/v1.0/drives/b!drive1/items/F1:/{quote(expected, safe='')}:/content")


def test_the_upload_takes_every_id_ariba_takes():
    """One id rule for read and upload: the patterns are the same (the
    SharePoint module repeats them rather than import ``agents.ariba_*``)."""
    assert documents.EVENT_ID_RE.pattern == ariba_tools._ID_RE.pattern
    assert documents.DOCUMENT_ID_RE.pattern == ariba_tools._DOCUMENT_ID_RE.pattern


@pytest.mark.parametrize("event_id", ["Doc1.2", "Doc_1-2", "E" * 64, "a.b.c"])
def test_an_event_id_ariba_takes_is_taken(event_id):
    assert ariba_tools.is_id(event_id) and documents.event_id_ok(event_id)


@pytest.mark.parametrize("event_id", [".", "..", "...", "", "E" * 65, "a/b", 7])
def test_an_event_id_ariba_refuses_is_refused(event_id):
    assert not ariba_tools.is_id(event_id) and not documents.event_id_ok(event_id)


def test_the_longest_opaque_document_id_is_taken():
    longest = "d" + "f" * 64
    assert ariba_tools._DOCUMENT_ID_RE.fullmatch(longest)
    assert documents.document_id_ok(longest)
    assert documents.document_id_ok(ALPHA_DOC)
    assert not documents.document_id_ok("d" + "f" * 65)
    assert not documents.document_id_ok("x0a1")
