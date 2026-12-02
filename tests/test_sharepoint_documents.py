"""``upload_document`` of ``builtin:sharepoint``: a PDF the agent read (from
the agent's document shelf) stored in the pinned upload folder, sent once.

No network, no tenant required: Microsoft Graph is an ``httpx.MockTransport``.

Run:  python -m pytest tests/test_sharepoint_documents.py
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import httpx  # noqa: E402
import pytest  # noqa: E402

import agents.sharepoint_documents as documents  # noqa: E402
from agents.document_shelf import DocumentShelf, ShelvedDocument  # noqa: E402
from agents.sharepoint_tools import activity_summary, sharepoint_toolset  # noqa: E402
from tests.sharepoint_helpers import PINS, SITE, VIEWS  # noqa: E402

FOLDER = "Reports/RFP 2026"
UPLOAD = {"site": SITE, "library": "Documents", "upload_folder": FOLDER,
          "allow_upload": True, "destination": "GRAPH"}
NOW = datetime(2026, 12, 1, 10, 15, 7, tzinfo=timezone.utc)
FOLDER_PATH = f"/v1.0/drives/b!drive1/root:/{FOLDER}"
MARKER = "zz-planted-marker-zz"
PDF = b"%PDF-1.7\n" + b"x" * 200 + b"\n%%EOF\n"
EVENT, SUPPLIER, DOC = "Doc9001", "S100", "d0a1b2c3d4"
DOC_FILE = f"{EVENT}_Example Ltd_Offer part 1_{DOC}.pdf"
UNKNOWN_HINT = "check the folder before trying again"


def _doc(**changes) -> ShelvedDocument:
    fields = {"event_id": EVENT, "supplier": SUPPLIER, "document_id": DOC, "data": PDF,
              "media_type": "application/pdf", "file_name": "Offer part 1.PDF",
              "supplier_name": "Example Ltd"}
    return ShelvedDocument(**(fields | changes))


class _Exploding(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.read = False

    async def __aiter__(self):
        self.read = True
        raise AssertionError("the body of this answer was read")
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        pass


class FakeGraph:
    """Site, library and folder reads; ``put`` answers the PUT (``None`` = a
    201 with a drive item)."""

    def __init__(self, put=None) -> None:
        self.put = put
        self.requests: list[httpx.Request] = []

    @property
    def puts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "PUT"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/sites/example.sharepoint.com:/sites/planning":
            return httpx.Response(200, json={"id": "example.sharepoint.com,g1,g2"})
        if request.method == "GET" and path == "/v1.0/sites/example.sharepoint.com,g1,g2/drives":
            return httpx.Response(200, json={"value": [{"id": "b!drive1", "name": "Documents"}]})
        if request.method == "GET" and path == FOLDER_PATH:
            return httpx.Response(200, json={"id": "F1", "folder": {"childCount": 0}})
        if request.method == "PUT":
            if self.put is not None:
                return self.put(request)
            return httpx.Response(201, json={
                "name": DOC_FILE, "size": len(PDF),
                "webUrl": f"https://example.sharepoint.com/sites/planning/{MARKER}.pdf"})
        return httpx.Response(404)

    def client(self, auth: httpx.Auth | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://graph.microsoft.com",
                                 headers={"Authorization": "Bearer graph-token"},
                                 auth=auth, transport=httpx.MockTransport(self.handler))


def _shelf(*docs: ShelvedDocument) -> DocumentShelf:
    shelf = DocumentShelf()
    for doc in docs or (_doc(),):
        shelf.put(doc)
    return shelf


def _toolset(graph: FakeGraph, config: dict | None = None, *, shelf=None, auth=None):
    return sharepoint_toolset(config or UPLOAD, http=graph.client(auth), clock=lambda: NOW,
                              shelf=_shelf() if shelf is None else shelf)


_RUNS = itertools.count()


async def _store(toolset, event_id=EVENT, supplier=SUPPLIER, document_id=DOC, *,
                 run_id: str | None = ""):
    run = f"run-{next(_RUNS)}" if run_id == "" else run_id
    return await toolset.tools["upload_document"].function(
        SimpleNamespace(run_id=run), event_id=event_id, supplier=supplier,
        document_id=document_id)


def _loud(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    for logger in ("httpx", "httpcore", "agents.sharepoint_tools", "agents.sharepoint_upload",
                   "agents.sharepoint_documents"):
        caplog.set_level(logging.DEBUG, logger=logger)


# --- registration -------------------------------------------------------------

def test_an_upload_entry_with_a_shelf_has_upload_document():
    toolset = _toolset(FakeGraph())
    assert set(toolset.tools) == {"upload_workbook", "upload_document"}
    tool = toolset.tools["upload_document"]
    assert tool.takes_ctx
    assert list(inspect.signature(tool.function).parameters) == [
        "ctx", "event_id", "supplier", "document_id"]
    assert tool.function_schema.json_schema["required"] == [
        "event_id", "supplier", "document_id"]


def test_a_workbook_entry_with_a_shelf_has_all_four_tools():
    config = {**PINS, "views": VIEWS, "destination": "GRAPH", "upload_folder": FOLDER,
              "allow_upload": True}
    assert set(_toolset(FakeGraph(), config).tools) == {
        "read_table", "read_calendar", "upload_workbook", "upload_document"}


@pytest.mark.parametrize("config, names", [
    (UPLOAD, {"upload_workbook"}),
    ({**PINS, "views": VIEWS, "destination": "GRAPH", "upload_folder": FOLDER,
      "allow_upload": True}, {"read_table", "read_calendar", "upload_workbook"}),
    ({**PINS, "views": VIEWS, "destination": "GRAPH"}, {"read_table", "read_calendar"}),
])
def test_without_a_shelf_the_tools_are_those_of_2_51_0(config, names):
    toolset = sharepoint_toolset(config, http=FakeGraph().client(), clock=lambda: NOW)
    assert set(toolset.tools) == names


@pytest.mark.parametrize("switch", [{"allow_upload": False}, {}])
def test_a_shelf_without_the_upload_switch_gives_no_upload_document(switch):
    config = {k: v for k, v in UPLOAD.items() if k != "allow_upload"} | switch
    assert set(_toolset(FakeGraph(), config).tools) == set()
    both = {**PINS, "views": VIEWS, "destination": "GRAPH", "upload_folder": FOLDER, **switch}
    assert set(_toolset(FakeGraph(), both).tools) == {"read_table", "read_calendar"}


def test_the_docstring_tells_the_model_the_rules():
    doc = _toolset(FakeGraph()).tools["upload_document"].description or ""
    assert "read_document" in doc and "already_stored" in doc
    assert "upload_outcome_unknown" in doc and "6" in doc


def test_the_module_imports_no_ariba_module():
    import agents.sharepoint_tools as tools
    import agents.sharepoint_upload as upload
    for module in (documents, tools, upload):
        text = inspect.getsource(module)
        assert "from agents.ariba" not in text and "import agents.ariba" not in text


# --- the file name ----------------------------------------------------------------

@pytest.mark.parametrize("supplier_name, file_name, expected", [
    ("Example Ltd", "Offer part 1.PDF", f"{EVENT}_Example Ltd_Offer part 1_{DOC}.pdf"),
    ("Example Ltd", "offer.pdf", f"{EVENT}_Example Ltd_offer_{DOC}.pdf"),
    ("Example Ltd", "offer.Pdf.pdf", f"{EVENT}_Example Ltd_offer.Pdf_{DOC}.pdf"),
    ("Exämple/Ltd: \"A\"", "a//b\\c?.pdf", f"{EVENT}_Ex_mple_Ltd_ _A_a_b_c_{DOC}.pdf"),
    ("", "Offer.pdf", f"{EVENT}_{SUPPLIER}_Offer_{DOC}.pdf"),
    ("   ", "Offer.pdf", f"{EVENT}_{SUPPLIER}_Offer_{DOC}.pdf"),
    ("///", "Offer.pdf", f"{EVENT}_{SUPPLIER}_Offer_{DOC}.pdf"),
    ("Example Ltd", ".pdf", f"{EVENT}_Example Ltd_file_{DOC}.pdf"),
    ("Example Ltd", "???", f"{EVENT}_Example Ltd_file_{DOC}.pdf"),
    (" .Example. ", "_ .Offer. _.pdf", f"{EVENT}_Example_Offer_{DOC}.pdf"),
    ("A__B", "c___d.pdf", f"{EVENT}_A_B_c_d_{DOC}.pdf"),
])
def test_the_file_name_is_built_from_the_shelf_entry(supplier_name, file_name, expected):
    doc = _doc(supplier_name=supplier_name, file_name=file_name)
    assert documents.document_file_name(doc) == expected


def test_the_parts_are_cut_to_40_and_60_characters():
    doc = _doc(supplier_name="S" * 100, file_name="N" * 100 + ".pdf")
    assert documents.document_file_name(doc) == f"{EVENT}_{'S' * 40}_{'N' * 60}_{DOC}.pdf"
    # A cut that ends in a space or dot is stripped again.
    doc = _doc(supplier_name="A" * 39 + " B", file_name="N" * 59 + ".x.pdf")
    assert documents.document_file_name(doc) == f"{EVENT}_{'A' * 39}_{'N' * 59}_{DOC}.pdf"


def test_the_name_is_deterministic():
    assert documents.document_file_name(_doc()) == documents.document_file_name(_doc())
    assert "2026" not in documents.document_file_name(_doc())


# --- success ------------------------------------------------------------------

async def test_one_put_of_the_shelf_bytes_as_pdf():
    graph = FakeGraph()
    out = await _store(_toolset(graph))
    assert out == {"stored": True, "file_name": DOC_FILE, "size": len(PDF),
                   "web_url": f"https://example.sharepoint.com/sites/planning/{MARKER}.pdf"}
    [put] = graph.puts
    assert put.url.path == f"/v1.0/drives/b!drive1/items/F1:/{DOC_FILE}:/content"
    assert dict(put.url.params) == {"@microsoft.graph.conflictBehavior": "fail"}
    assert put.headers["content-type"] == "application/pdf"
    assert put.headers["authorization"] == "Bearer graph-token"
    assert put.content == PDF


@pytest.mark.parametrize("web_url", [
    "http://example.sharepoint.com/x.pdf", "https://elsewhere.test/x.pdf", 42, None])
async def test_a_web_url_off_the_site_host_is_not_passed_on(web_url):
    graph = FakeGraph(lambda r: httpx.Response(201, json={"name": DOC_FILE, "webUrl": web_url,
                                                          "size": "big"}))
    out = await _store(_toolset(graph))
    assert out == {"stored": True, "file_name": DOC_FILE, "size": None, "web_url": None}


async def test_a_409_is_already_stored_and_no_error():
    graph = FakeGraph(lambda r: httpx.Response(409, stream=_Exploding()))
    out = await _store(_toolset(graph))
    assert out == {"stored": False, "already_stored": True, "file_name": DOC_FILE}
    assert len(graph.puts) == 1


# --- refusals before anything is sent ---------------------------------------------

async def test_a_document_not_on_the_shelf_is_unknown_document():
    graph = FakeGraph()
    out = await _store(_toolset(graph, shelf=DocumentShelf()))
    assert out == {"error": {"code": "unknown_document",
                             "message": "this document was not read in the last 30 minutes",
                             "hint": "read it with read_document first, then store it"}}
    assert graph.requests == []


async def test_another_supplier_or_event_is_not_the_shelf_entry():
    graph = FakeGraph()
    toolset = _toolset(graph)
    assert (await _store(toolset, supplier="S999"))["error"]["code"] == "unknown_document"
    assert (await _store(toolset, event_id="Doc9002"))["error"]["code"] == "unknown_document"
    assert graph.requests == []


@pytest.mark.parametrize("kwargs", [
    {"event_id": "Doc/9001"}, {"event_id": ""}, {"event_id": "E" * 65},
    {"event_id": 9001}, {"document_id": "d0a1 b2"}, {"document_id": "../x"},
    {"document_id": None}, {"supplier": 7}, {"supplier": ""},
])
async def test_an_id_of_another_form_is_invalid_id_and_nothing_is_sent(kwargs):
    graph = FakeGraph()
    bad = {"event_id": EVENT, "supplier": SUPPLIER, "document_id": DOC} | kwargs
    shelf = _shelf(_doc(**{k: v for k, v in bad.items() if isinstance(v, str)}))
    out = await _store(_toolset(graph, shelf=shelf), **bad)
    assert out["error"]["code"] == "invalid_id"
    assert graph.requests == []
    assert MARKER not in json.dumps(out)


async def test_a_shelf_entry_that_is_not_a_pdf_is_unsupported_type():
    graph = FakeGraph()
    out = await _store(_toolset(graph, shelf=_shelf(_doc(media_type="image/png"))))
    assert out["error"]["code"] == "unsupported_type"
    assert graph.requests == []


# --- outcomes of the PUT ----------------------------------------------------------

@pytest.mark.parametrize("status, code", [
    (401, "graph_unauthorized"), (403, "graph_forbidden"), (404, "folder_not_found"),
    (413, "too_large"), (429, "graph_throttled"), (400, "graph_error"),
    (500, "upload_outcome_unknown"), (503, "upload_outcome_unknown"),
    (302, "upload_outcome_unknown"), (202, "upload_outcome_unknown"),
])
async def test_every_answer_is_sent_once_and_its_body_is_never_read(status, code, caplog):
    _loud(caplog)
    bodies: list[_Exploding] = []

    def answer(request):
        body = _Exploding()
        bodies.append(body)
        return httpx.Response(status, stream=body)

    graph = FakeGraph(answer)
    out = await _store(_toolset(graph))
    assert out["error"]["code"] == code
    assert len(graph.puts) == 1
    assert not any(b.read for b in bodies)
    if code == "upload_outcome_unknown":
        assert out["error"]["hint"] == UNKNOWN_HINT
    assert FOLDER not in caplog.text and DOC_FILE not in caplog.text
    assert "Example Ltd" not in caplog.text


@pytest.mark.parametrize("error", [httpx.ReadTimeout("t"), httpx.RemoteProtocolError("p")])
async def test_a_transport_failure_once_sent_is_outcome_unknown(error):
    graph = FakeGraph()

    def raises(request):
        raise error

    graph.put = raises
    out = await _store(_toolset(graph))
    assert out["error"]["code"] == "upload_outcome_unknown"
    assert len(graph.puts) == 1


async def test_a_failure_before_sending_is_graph_unreachable():
    graph = FakeGraph()

    class Unsent(httpx.Auth):
        """Prepares nothing: the PUT is refused before the transport."""

        async def async_auth_flow(self, request):
            if request.method == "PUT":
                raise httpx.ConnectError("c")
            yield request

    out = await _store(_toolset(graph, auth=Unsent()))
    assert out["error"]["code"] == "graph_unreachable"
    assert graph.puts == []


async def test_a_401_is_not_retried():
    class RetriesOn401(httpx.Auth):
        async def async_auth_flow(self, request):
            response = yield request
            if response.status_code == 401:
                yield request

    graph = FakeGraph(lambda r: httpx.Response(401))
    out = await _store(_toolset(graph, auth=RetriesOn401()))
    assert out["error"]["code"] == "graph_unauthorized"
    assert len(graph.puts) == 1


async def test_nothing_graph_says_reaches_the_answer_or_the_log(caplog):
    _loud(caplog)
    graph = FakeGraph(lambda r: httpx.Response(403, json={"error": MARKER}))
    out = await _store(_toolset(graph))
    assert MARKER not in json.dumps(out) and MARKER not in caplog.text


async def test_the_request_lines_of_folder_and_put_are_not_logged(caplog):
    _loud(caplog)
    out = await _store(_toolset(FakeGraph()))
    assert out["stored"] is True
    assert "RFP" not in caplog.text and EVENT not in caplog.text
    assert "Example" not in caplog.text and "Offer" not in caplog.text
    assert "/drives" in caplog.text  # the library reads are logged as before


# --- budget -----------------------------------------------------------------------

def test_the_budget_is_six_documents_per_run():
    assert documents.MAX_RUN_DOCUMENT_UPLOADS == 6
    assert "upload_budget" in documents.ERROR_CODES


def _many(n: int) -> DocumentShelf:
    return _shelf(*[_doc(document_id=f"d{i}") for i in range(n)])


async def test_a_seventh_document_of_one_run_is_refused():
    graph = FakeGraph()
    toolset = _toolset(graph, shelf=_many(7))
    for i in range(6):
        assert (await _store(toolset, document_id=f"d{i}", run_id="r"))["stored"] is True
    out = await _store(toolset, document_id="d6", run_id="r")
    assert out["error"]["code"] == "upload_budget"
    assert len(graph.puts) == 6
    # Another run has its own budget.
    assert (await _store(toolset, document_id="d6", run_id="other"))["stored"] is True


async def test_the_workbook_budget_is_not_shared():
    graph = FakeGraph()
    toolset = _toolset(graph, shelf=_many(6))
    for i in range(6):
        assert (await _store(toolset, document_id=f"d{i}", run_id="r"))["stored"] is True
    sheets = [{"name": "S", "columns": ["a"], "rows": [[1]]}]
    graph.put = lambda r: httpx.Response(201, json={"name": "x"})
    for _ in range(3):
        out = await toolset.tools["upload_workbook"].function(
            SimpleNamespace(run_id="r"), name="Report", sheets=sheets)
        assert "error" not in out


async def test_refusals_and_already_stored_give_the_budget_back():
    graph = FakeGraph(lambda r: httpx.Response(409))
    toolset = _toolset(graph, shelf=_many(1))
    for _ in range(8):
        out = await _store(toolset, document_id="d0", run_id="r")
        assert out.get("already_stored") is True
    for _ in range(8):
        assert (await _store(toolset, document_id="dfff", run_id="r"))["error"]["code"] \
            == "unknown_document"
    graph.put = lambda r: httpx.Response(403)
    for _ in range(8):
        assert (await _store(toolset, document_id="d0", run_id="r"))["error"]["code"] \
            == "graph_forbidden"
    graph.put = None
    assert (await _store(toolset, document_id="d0", run_id="r"))["stored"] is True


async def test_an_unknown_outcome_keeps_the_budget():
    graph = FakeGraph(lambda r: httpx.Response(500))
    toolset = _toolset(graph, shelf=_many(1))
    for _ in range(6):
        out = await _store(toolset, document_id="d0", run_id="r")
        assert out["error"]["code"] == "upload_outcome_unknown"
    assert (await _store(toolset, document_id="d0", run_id="r"))["error"]["code"] \
        == "upload_budget"
    assert len(graph.puts) == 6


async def test_a_cancellation_keeps_the_budget():
    started = asyncio.Event()

    async def hang(*args, **kwargs):
        started.set()
        await asyncio.sleep(3600)

    toolset = _toolset(FakeGraph(), shelf=_many(1))
    target = toolset.tools["upload_document"].function
    for _ in range(6):
        started.clear()
        import agents.sharepoint_upload as upload
        original = upload.FolderUpload._put
        upload.FolderUpload._put = hang
        try:
            task = asyncio.create_task(target(SimpleNamespace(run_id="r"), event_id=EVENT,
                                              supplier=SUPPLIER, document_id="d0"))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            upload.FolderUpload._put = original
    out = await _store(toolset, document_id="d0", run_id="r")
    assert out["error"]["code"] == "upload_budget"


# --- activity and argument preview ------------------------------------------------

@pytest.mark.parametrize("tool", ["upload_document", "sharepoint_upload_document",
                                  "sharepoint_0_upload_document"])
def test_the_activity_line_never_names_the_file(tool):
    ok = {"stored": True, "file_name": DOC_FILE, "size": 1234, "web_url": "https://x"}
    assert activity_summary(tool, ok) == "upload_document: stored, 1234 bytes"
    assert activity_summary(tool, {**ok, "size": None}) == "upload_document: stored, ? bytes"
    dup = {"stored": False, "already_stored": True, "file_name": DOC_FILE}
    assert activity_summary(tool, dup) == "upload_document: already stored"
    err = {"error": {"code": "unknown_document", "message": "m", "hint": "h"}}
    assert activity_summary(tool, err) == "error: unknown_document"
    assert activity_summary(tool, "text") == "upload_document: no summary"


def test_other_names_get_no_document_line():
    assert activity_summary("other_upload_document", {"stored": True}) is None
    assert activity_summary("upload_documents", {"stored": True}) is None


@pytest.mark.parametrize("tool", ["upload_document", "sharepoint_upload_document",
                                  "sharepoint_0_upload_document"])
def test_the_argument_preview_keeps_the_three_ids(tool):
    from agents.run_activity import _detail_for, redact_args

    args = {"event_id": EVENT, "supplier": SUPPLIER, "document_id": DOC}
    # The default preview: the tool takes only these three ids, nothing else
    # exists to hide.
    assert redact_args(tool, args) is args
    assert _detail_for(tool, args) == \
        f"event_id={EVENT}, supplier={SUPPLIER}, document_id={DOC}"
    assert list(inspect.signature(_toolset(FakeGraph()).tools["upload_document"].function)
                .parameters) == ["ctx", "event_id", "supplier", "document_id"]


def test_the_abap_assistant_denies_upload_document():
    from agents.ide.readonly import READONLY_POLICY

    assert "upload_document" not in READONLY_POLICY
