"""``upload_workbook`` of ``builtin:sharepoint``: one new workbook into the
pinned upload folder, sent exactly once.

No network, no tenant required: Microsoft Graph is an ``httpx.MockTransport``.

Run:  python -m pytest tests/test_sharepoint_upload.py
"""

from __future__ import annotations

import inspect
import io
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

import agents.sharepoint_upload as upload  # noqa: E402
from agents.sharepoint_tools import activity_summary, sharepoint_toolset  # noqa: E402
from tests.sharepoint_helpers import PINS, SITE, VIEWS, build_workbook  # noqa: E402

FOLDER = "Reports/RFP 2026"
UPLOAD = {"site": SITE, "library": "Documents", "upload_folder": FOLDER,
          "allow_upload": True, "destination": "GRAPH"}
NOW = datetime(2026, 12, 1, 10, 15, 7, tzinfo=timezone.utc)
FILE = "Report_2026-12-01_101507.xlsx"
FOLDER_PATH = f"/v1.0/drives/b!drive1/root:/{FOLDER}"
PUT_PATH = f"/v1.0/drives/b!drive1/items/F1:/{FILE}:/content"
SHEETS = [{"name": "Summary", "columns": ["Supplier", "Score"],
           "rows": [["Example Ltd", 7], ["Sample plc", 9]]},
          {"name": "Notes", "columns": ["Note"], "rows": [["checked"]]}]
MARKER = "zz-planted-marker-zz"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class _Exploding(httpx.AsyncByteStream):
    """A response body that must never be read."""

    def __init__(self) -> None:
        self.read = False

    async def __aiter__(self):
        self.read = True
        raise AssertionError("the body of this answer was read")
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        pass


class FakeGraph:
    """Site and library reads, and the upload as ``put``: a callable that
    answers the PUT request (``None`` = a 201 with a proper drive item)."""

    def __init__(self, put=None, folder=None) -> None:
        self.put = put
        # Answers the folder GET (``None`` = a folder item of id ``F1``).
        self.folder = folder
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
            if self.folder is not None:
                return self.folder(request)
            return httpx.Response(200, json={"id": "F1", "folder": {"childCount": 0}})
        if request.method == "PUT":
            if self.put is not None:
                return self.put(request)
            return httpx.Response(201, json={
                "name": FILE, "size": 1234,
                "webUrl": f"https://example.sharepoint.com/sites/planning/{MARKER}.xlsx"})
        return httpx.Response(404)

    def client(self, auth: httpx.Auth | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://graph.microsoft.com",
                                 headers={"Authorization": "Bearer graph-token"},
                                 auth=auth, transport=httpx.MockTransport(self.handler))


def _toolset(graph: FakeGraph, config: dict | None = None, *, auth=None):
    return sharepoint_toolset(config or UPLOAD, http=graph.client(auth), clock=lambda: NOW)


_RUNS = itertools.count()


async def _upload(toolset, name: str = "Report", sheets=None, *, run_id: str | None = ""):
    """One call of the tool, as pydantic-ai makes it (only ``ctx.run_id`` is
    read). Each call is a run of its own unless ``run_id`` names one."""
    run = f"run-{next(_RUNS)}" if run_id == "" else run_id
    return await toolset.tools["upload_workbook"].function(
        SimpleNamespace(run_id=run), name=name, sheets=SHEETS if sheets is None else sheets)


def _loud(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    for logger in ("httpx", "httpcore", "agents.sharepoint_tools", "agents.sharepoint_upload"):
        caplog.set_level(logging.DEBUG, logger=logger)


# --- registration -------------------------------------------------------------

def test_an_upload_only_entry_has_the_upload_tool_and_no_reading_tool():
    toolset = _toolset(FakeGraph())
    assert set(toolset.tools) == {"upload_workbook"}
    assert list(inspect.signature(toolset.tools["upload_workbook"].function).parameters) == [
        "ctx", "name", "sheets"]
    assert toolset.tools["upload_workbook"].takes_ctx


@pytest.mark.parametrize("switch", [{"allow_upload": False}, {}])
def test_without_the_switch_there_is_no_upload_tool(switch):
    config = {k: v for k, v in UPLOAD.items() if k != "allow_upload"} | switch
    assert set(_toolset(FakeGraph(), config).tools) == set()
    both = {**PINS, "views": VIEWS, "destination": "GRAPH", "upload_folder": FOLDER, **switch}
    assert set(_toolset(FakeGraph(), both).tools) == {"read_table", "read_calendar"}


def test_an_entry_with_a_workbook_and_the_switch_has_all_three_tools():
    config = {**PINS, "views": VIEWS, "destination": "GRAPH", "upload_folder": FOLDER,
              "allow_upload": True}
    assert set(_toolset(FakeGraph(), config).tools) == {
        "read_table", "read_calendar", "upload_workbook"}


def test_the_upload_tool_takes_its_sheets_as_docgens_sheet_spec():
    schema = _toolset(FakeGraph()).tools["upload_workbook"].function_schema.json_schema
    assert schema["required"] == ["name", "sheets"]
    sheet = json.dumps(schema)
    assert "columns" in sheet and "rows" in sheet


# --- success ------------------------------------------------------------------

async def test_one_put_into_the_pinned_folder_with_a_timestamped_name():
    graph = FakeGraph()
    out = await _upload(_toolset(graph))
    assert out == {"file_name": FILE, "size": 1234,
                   "web_url": f"https://example.sharepoint.com/sites/planning/{MARKER}.xlsx",
                   "sheets": 2, "rows": 3}
    [put] = graph.puts
    assert put.url.path == PUT_PATH
    assert put.url.raw_path.startswith(
        b"/v1.0/drives/b!drive1/items/F1:/Report_2026-12-01_101507.xlsx:/content")
    assert dict(put.url.params) == {"@microsoft.graph.conflictBehavior": "fail"}
    assert put.headers["content-type"] == XLSX
    assert put.headers["authorization"] == "Bearer graph-token"
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(put.content), read_only=True)
    assert book.sheetnames == ["Summary", "Notes"]
    assert [list(r) for r in book["Summary"].iter_rows(values_only=True)] == [
        ["Supplier", "Score"], ["Example Ltd", 7], ["Sample plc", 9]]


async def test_a_200_is_a_success_as_well():
    graph = FakeGraph(lambda r: httpx.Response(200, json={"name": FILE}))
    out = await _upload(_toolset(graph))
    assert out == {"file_name": FILE, "size": None, "web_url": None, "sheets": 2, "rows": 3}


@pytest.mark.parametrize("web_url", [
    "http://example.sharepoint.com/sites/planning/x.xlsx",
    "https://elsewhere.test/x.xlsx",
    "https://user@example.sharepoint.com/x.xlsx",
    "https://example.sharepoint.com:8443/x.xlsx",
    42, None, "not a url",
])
async def test_a_web_url_off_the_site_host_is_not_passed_on(web_url):
    graph = FakeGraph(lambda r: httpx.Response(201, json={"name": FILE, "webUrl": web_url,
                                                          "size": "big"}))
    out = await _upload(_toolset(graph))
    assert out["web_url"] is None and out["size"] is None
    assert out["file_name"] == FILE


async def test_the_library_is_resolved_once_for_two_uploads():
    graph = FakeGraph()
    toolset = _toolset(graph)
    await _upload(toolset)
    await _upload(toolset, name="Second")
    gets = [r.url.path for r in graph.requests if r.method == "GET"]
    # site, drives and the folder, once each; then two PUTs.
    assert gets == ["/v1.0/sites/example.sharepoint.com:/sites/planning",
                    "/v1.0/sites/example.sharepoint.com,g1,g2/drives", FOLDER_PATH]
    assert len(graph.puts) == 2


# --- the name -------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "", " Report", "Report ", "Report.", ".hidden", "-x", "a/b", "a\\b", "a:b", "R%20",
    "x" * 81, "Rapporté", "a\nb", 7, None,
])
async def test_a_name_outside_the_rule_is_refused_before_anything_is_sent(name):
    graph = FakeGraph()
    out = await _upload(_toolset(graph), name=name)
    assert out["error"]["code"] == "invalid_name"
    assert graph.requests == []
    if isinstance(name, str) and name:
        assert name not in json.dumps(out)


@pytest.mark.parametrize("name", ["R", "RFP 2026 evaluation", "a_b-c.d", "x" * 80, "9"])
async def test_a_name_inside_the_rule_is_used(name):
    graph = FakeGraph()
    out = await _upload(_toolset(graph), name=name)
    assert out["file_name"] == f"{name}_2026-12-01_101507.xlsx"


# --- refusals before anything is sent -------------------------------------------

@pytest.mark.parametrize("sheets", [
    [],
    [{"name": "S", "columns": ["a"], "rows": [[float("nan")]]}],
    [{"name": "S", "columns": ["a"] * 101, "rows": []}],
])
async def test_a_sheet_docgen_refuses_is_invalid_sheets_and_nothing_is_sent(sheets):
    graph = FakeGraph()
    out = await _upload(_toolset(graph), sheets=sheets)
    assert out["error"]["code"] == "invalid_sheets"
    assert out["error"]["message"]
    assert graph.puts == []


async def test_a_sheet_that_is_no_sheet_spec_is_invalid_sheets():
    graph = FakeGraph()
    out = await _upload(_toolset(graph), sheets=[{"name": "S", "columns": "x", "rows": 5}])
    assert out["error"]["code"] == "invalid_sheets"
    assert graph.puts == []


async def test_a_workbook_over_the_cap_is_too_large_and_nothing_is_sent(monkeypatch):
    monkeypatch.setattr(upload, "MAX_UPLOAD_BYTES", 100)
    graph = FakeGraph()
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "too_large"
    assert graph.puts == []


def test_the_cap_is_four_megabytes():
    assert upload.MAX_UPLOAD_BYTES == 4 * 1024 * 1024


async def test_a_destination_that_cannot_be_used_keeps_its_code(caplog):
    from agents.destination import DestinationError

    class Broken(httpx.Auth):
        async def async_auth_flow(self, request):
            raise DestinationError(f"{MARKER} destination text")
            yield request  # pragma: no cover

    _loud(caplog)
    graph = FakeGraph()
    out = await _upload(_toolset(graph, auth=Broken()))
    assert out["error"]["code"] == "destination_error"
    assert graph.requests == []
    assert MARKER not in json.dumps(out) and MARKER not in caplog.text


async def test_a_destination_failure_at_the_put_itself_is_destination_error(caplog):
    """The library is resolved; the PUT's own auth fails before it leaves."""
    from agents.destination import DestinationError

    class FailsOnPut(httpx.Auth):
        async def async_auth_flow(self, request):
            if request.method == "PUT":
                raise DestinationError(MARKER)
            yield request

    graph = FakeGraph()
    out = await _upload(_toolset(graph, auth=FailsOnPut()))
    assert out["error"]["code"] == "destination_error"
    assert graph.puts == []


async def test_no_token_before_the_put_is_token_failed():
    from agents.client_credentials import ClientCredentialsError

    class NoToken(httpx.Auth):
        async def async_auth_flow(self, request):
            if request.method == "PUT":
                raise ClientCredentialsError(MARKER)
            yield request

    graph = FakeGraph()
    out = await _upload(_toolset(graph, auth=NoToken()))
    assert out["error"]["code"] == "token_failed"
    assert graph.puts == []


# --- outcomes of the PUT ----------------------------------------------------------

UNKNOWN_HINT = "check the folder before trying again"


@pytest.mark.parametrize("status, code", [
    (409, "name_taken"), (401, "graph_unauthorized"), (403, "graph_forbidden"),
    (404, "folder_not_found"), (429, "graph_throttled"), (400, "graph_error"),
    (413, "too_large"),
    (500, "upload_outcome_unknown"), (502, "upload_outcome_unknown"),
    (503, "upload_outcome_unknown"), (504, "upload_outcome_unknown"),
    (302, "upload_outcome_unknown"), (202, "upload_outcome_unknown"),
    (204, "upload_outcome_unknown"),
])
async def test_every_answer_is_sent_once_and_its_body_is_never_read(status, code, caplog):
    _loud(caplog)
    bodies: list[_Exploding] = []

    def answer(request):
        body = _Exploding()
        bodies.append(body)
        headers = {"Location": "https://elsewhere.test/x"} if status == 302 else {}
        return httpx.Response(status, stream=body, headers=headers)

    graph = FakeGraph(answer)
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == code
    assert len(graph.puts) == 1
    assert not any(b.read for b in bodies)
    if code == "upload_outcome_unknown":
        assert out["error"]["hint"] == UNKNOWN_HINT
    assert FOLDER not in caplog.text and FILE not in caplog.text


@pytest.mark.parametrize("body", [
    b"[1, 2]", b"\"text\"", b"not json", json.dumps({"size": 1}).encode(),
    json.dumps({"name": 7}).encode(), b"",
])
async def test_a_2xx_that_is_no_drive_item_is_outcome_unknown(body):
    graph = FakeGraph(lambda r: httpx.Response(201, content=body))
    out = await _upload(_toolset(graph))
    assert out["error"] == {"code": "upload_outcome_unknown",
                            "message": out["error"]["message"], "hint": UNKNOWN_HINT}
    assert len(graph.puts) == 1


async def test_a_2xx_body_over_the_cap_is_outcome_unknown(monkeypatch):
    monkeypatch.setattr(upload, "MAX_ANSWER_BYTES", 10)
    graph = FakeGraph(lambda r: httpx.Response(201, json={"name": FILE, "pad": "x" * 100}))
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "upload_outcome_unknown"


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout("t"), httpx.WriteTimeout("t"), httpx.ConnectError("c"),
    httpx.RemoteProtocolError("p"), httpx.ReadError("r"),
])
async def test_a_transport_failure_once_the_request_left_is_outcome_unknown(error, caplog):
    _loud(caplog)
    graph = FakeGraph()

    def raises(request):
        raise error

    graph.put = raises
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "upload_outcome_unknown"
    assert out["error"]["hint"] == UNKNOWN_HINT
    assert len(graph.puts) == 1
    assert FOLDER not in caplog.text


async def test_a_401_is_not_retried_by_the_clients_auth():
    """Both Graph auths (destination, client credentials) send a request
    again after a 401: not this one."""
    class RetriesOn401(httpx.Auth):
        def __init__(self) -> None:
            self.prepared_retry = False

        async def async_auth_flow(self, request):
            response = yield request
            if response.status_code == 401:
                self.prepared_retry = True
                yield request

    auth = RetriesOn401()
    graph = FakeGraph(lambda r: httpx.Response(401))
    out = await _upload(_toolset(graph, auth=auth))
    assert out["error"]["code"] == "graph_unauthorized"
    assert len(graph.puts) == 1
    # The auth was told: it can drop a refused credential for the next call.
    assert auth.prepared_retry


async def test_an_auth_that_fails_preparing_its_retry_still_answers_unauthorized():
    from agents.destination import DestinationError

    class FailsAfter(httpx.Auth):
        async def async_auth_flow(self, request):
            response = yield request
            if request.method == "PUT" and response.status_code == 401:
                raise DestinationError(MARKER)

    graph = FakeGraph(lambda r: httpx.Response(401))
    out = await _upload(_toolset(graph, auth=FailsAfter()))
    assert out["error"]["code"] == "graph_unauthorized"
    assert len(graph.puts) == 1


async def test_a_redirect_is_not_followed():
    graph = FakeGraph(lambda r: httpx.Response(
        307, headers={"Location": "https://graph.microsoft.com/v1.0/elsewhere"}))
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "upload_outcome_unknown"
    assert len(graph.requests) == 4  # site, drives, folder, the one PUT


async def test_an_unexpected_error_before_sending_is_upload_failed_by_class(monkeypatch,
                                                                             caplog):
    import agents.webchat.docgen as docgen

    def boom(_sheets):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(docgen, "build_xlsx", boom)
    _loud(caplog)
    graph = FakeGraph()
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "upload_failed"
    assert graph.puts == []
    assert MARKER not in caplog.text and "RuntimeError" in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


async def test_an_unexpected_error_after_sending_is_outcome_unknown(caplog):
    _loud(caplog)
    graph = FakeGraph()

    def raises(request):
        raise RuntimeError(MARKER)

    graph.put = raises
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "upload_outcome_unknown"
    assert len(graph.puts) == 1
    assert MARKER not in caplog.text


async def test_nothing_graph_says_reaches_the_answer_or_the_log(caplog):
    _loud(caplog)
    graph = FakeGraph(lambda r: httpx.Response(403, json={"error": MARKER}))
    out = await _upload(_toolset(graph))
    assert MARKER not in json.dumps(out) and MARKER not in caplog.text


async def test_the_request_line_with_the_folder_is_not_logged(caplog):
    _loud(caplog)
    await _upload(_toolset(FakeGraph()))
    assert "RFP" not in caplog.text and "Report_" not in caplog.text
    # The library reads are still logged by httpx as before.
    assert "/drives" in caplog.text


async def test_a_cancellation_goes_through(monkeypatch):
    import asyncio

    graph = FakeGraph()

    def cancelled(request):
        raise asyncio.CancelledError

    graph.put = cancelled
    with pytest.raises(asyncio.CancelledError):
        await _upload(_toolset(graph))


async def test_the_build_runs_off_the_event_loop(monkeypatch):
    import threading

    import agents.webchat.docgen as docgen

    real = docgen.build_xlsx
    threads: list[threading.Thread] = []

    def spy(sheets):
        threads.append(threading.current_thread())
        return real(sheets)

    monkeypatch.setattr(docgen, "build_xlsx", spy)
    await _upload(_toolset(FakeGraph()))
    assert threads and threads[0] is not threading.main_thread()


async def test_a_workbook_entry_and_an_upload_share_the_library_resolution():
    from tests.sharepoint_helpers import FakeGraph as ReadGraph

    data = build_workbook({})
    reads = ReadGraph(data)
    graph = FakeGraph()

    def handler(request):
        if request.method == "PUT" or request.url.path == FOLDER_PATH:
            return graph.handler(request)
        return reads._graph(request)

    client = httpx.AsyncClient(base_url="https://graph.microsoft.com",
                               transport=httpx.MockTransport(handler))
    config = {**PINS, "views": VIEWS, "destination": "GRAPH", "upload_folder": FOLDER,
              "allow_upload": True}
    toolset = sharepoint_toolset(config, http=client, clock=lambda: NOW,
                                 download_transport=reads.download_transport())
    await toolset.tools["read_table"].function(view="team")
    out = await _upload(toolset)
    assert out["file_name"] == FILE
    paths = [r.url.path for r in reads.requests]
    assert paths.count("/v1.0/sites/example.sharepoint.com,g1,g2/drives") == 1


def test_the_default_clock_is_utc():
    name = upload.upload_file_name("R", upload.utc_now())
    assert name.startswith("R_") and name.endswith(".xlsx")
    assert upload.utc_now().tzinfo is not None


# --- what a run keeps -----------------------------------------------------------

@pytest.mark.parametrize("tool", ["upload_workbook", "sharepoint_upload_workbook",
                                  "sharepoint_0_upload_workbook"])
def test_the_activity_line_is_counts_only(tool):
    ok = {"file_name": FILE, "size": 1, "web_url": "https://x", "sheets": 2, "rows": 3}
    assert activity_summary(tool, ok) == "upload_workbook: 2 sheets, 3 rows"
    err = {"error": {"code": "upload_outcome_unknown", "message": "m", "hint": "h"}}
    assert activity_summary(tool, err) == "error: upload_outcome_unknown"
    assert activity_summary(tool, "text") == "upload_workbook: no summary"


def test_other_names_get_no_upload_line():
    assert activity_summary("other_upload_workbook", {"sheets": 1}) is None
    assert activity_summary("upload_workbooks", {"sheets": 1}) is None


@pytest.mark.parametrize("tool", ["upload_workbook", "sharepoint_upload_workbook",
                                  "sharepoint_3_upload_workbook"])
def test_the_argument_preview_keeps_the_name_and_the_sheet_count(tool):
    from agents.run_activity import redact_args

    args = {"name": "Report", "sheets": SHEETS, "extra": MARKER}
    assert redact_args(tool, args) == {"name": "Report", "sheets": 2}
    assert redact_args(tool, json.dumps(args)) == {"name": "Report", "sheets": 2}
    assert redact_args(tool, {"name": f"bad/{MARKER}", "sheets": SHEETS}) == {"sheets": 2}
    assert redact_args(tool, {"name": "Report", "sheets": MARKER}) == {"name": "Report"}
    assert redact_args(tool, ["x", MARKER]) == f"<{len(json.dumps(['x', MARKER]))} chars>"
    assert redact_args(tool, f"not json {MARKER}") == f"<{len('not json ' + MARKER)} chars>"
    assert redact_args(tool, None) is None
    assert args["extra"] == MARKER  # the caller's object is not changed


def test_other_tools_arguments_are_unchanged():
    from agents.run_activity import redact_args

    args = {"name": "x", "sheets": []}
    assert redact_args("create_excel_workbook", args) is args


def test_the_abap_assistant_denies_the_upload():
    from agents.ide.readonly import READONLY_POLICY

    assert "upload_workbook" not in READONLY_POLICY


# --- the folder is resolved first and never created -----------------------------

@pytest.mark.parametrize("answer", [
    lambda r: httpx.Response(404, json={"error": MARKER}),
    lambda r: httpx.Response(200, json={"id": "F1", "file": {"mimeType": "x"}}),
    lambda r: httpx.Response(200, json={"id": "F1", "folder": "not an object"}),
])
async def test_a_folder_that_is_missing_or_no_folder_sends_no_put(answer, caplog):
    _loud(caplog)
    graph = FakeGraph(folder=answer)
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "folder_not_found"
    assert out["error"]["hint"]
    assert graph.puts == []
    assert MARKER not in json.dumps(out) and MARKER not in caplog.text
    assert "RFP" not in caplog.text


@pytest.mark.parametrize("status, code", [(401, "graph_unauthorized"),
                                          (403, "graph_forbidden"),
                                          (429, "graph_throttled"), (500, "graph_error")])
async def test_other_folder_read_failures_are_the_read_refusals(status, code):
    graph = FakeGraph(folder=lambda r: httpx.Response(status))
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == code
    assert graph.puts == []


@pytest.mark.parametrize("item_id", ["F/1", "F?1", "F#1", "F%2F", "F 1", "F\n1", "", 7, None,
                                     "x" * 300, ".", "..", "...", "....."])
async def test_a_folder_id_of_another_form_never_goes_into_a_url(item_id):
    graph = FakeGraph(folder=lambda r: httpx.Response(200, json={"id": item_id, "folder": {}}))
    out = await _upload(_toolset(graph))
    assert out["error"]["code"] == "graph_error"
    assert graph.puts == []


async def test_the_folder_get_asks_for_id_and_folder_only():
    graph = FakeGraph()
    await _upload(_toolset(graph))
    [get] = [r for r in graph.requests if r.url.path == FOLDER_PATH]
    assert dict(get.url.params) == {"$select": "id,folder"}


async def test_a_404_on_the_put_drops_the_cached_folder():
    graph = FakeGraph(lambda r: httpx.Response(404))
    toolset = _toolset(graph)
    out = await _upload(toolset)
    assert out["error"]["code"] == "folder_not_found"
    await _upload(toolset)
    assert [r.url.path for r in graph.requests].count(FOLDER_PATH) == 2
    assert len(graph.puts) == 2


async def test_the_folder_id_is_kept_for_the_library_cache_time(monkeypatch):
    import agents.sharepoint_upload as mod

    clock = [1000.0]
    monkeypatch.setattr(mod, "_monotonic", lambda: clock[0])
    graph = FakeGraph()
    toolset = _toolset(graph)
    await _upload(toolset)
    clock[0] += mod.FOLDER_CACHE_TTL_SECONDS - 1
    await _upload(toolset)
    assert [r.url.path for r in graph.requests].count(FOLDER_PATH) == 1
    clock[0] += 2
    await _upload(toolset)
    assert [r.url.path for r in graph.requests].count(FOLDER_PATH) == 2


def test_the_setup_notes_name_the_write_grant():
    import agents.sharepoint_tools as tools

    assert "write" in tools.__doc__ and "Sites.Selected" in tools.__doc__
    assert "upload" in tools.__doc__.split("**Setup, in brief.**")[1]


# --- the request lines stay out of the log, whatever happened to the filter -------

def _no_folder_in(caplog) -> None:
    assert "RFP" not in caplog.text and "Report_" not in caplog.text


async def test_a_logging_setup_that_drops_the_filter_does_not_uncover_the_folder(caplog):
    _loud(caplog)
    httpx_log = logging.getLogger("httpx")
    # What a non-incremental dictConfig / fileConfig naming ``httpx`` does.
    for installed in list(httpx_log.filters):
        httpx_log.removeFilter(installed)
    graph = FakeGraph()
    out = await _upload(_toolset(graph))
    assert out["file_name"] == FILE and len(graph.puts) == 1
    _no_folder_in(caplog)
    assert "/drives" in caplog.text  # httpx did log, at INFO
    assert [type(f).__name__ for f in httpx_log.filters].count("_NoDownloadUrl") == 1


async def test_the_filter_is_put_back_before_the_put_as_well(caplog, monkeypatch):
    # The folder is read (and cached) by a first upload; then the filter is
    # removed: the second upload sends only the PUT and must install it again.
    _loud(caplog)
    graph = FakeGraph()
    toolset = _toolset(graph)
    await _upload(toolset)
    httpx_log = logging.getLogger("httpx")
    for installed in list(httpx_log.filters):
        httpx_log.removeFilter(installed)
    caplog.clear()
    await _upload(toolset)
    assert len(graph.puts) == 2 and "PUT" in "".join(r.method for r in graph.requests)
    _no_folder_in(caplog)


async def test_a_reload_of_the_reading_module_does_not_uncover_the_folder(caplog):
    # The failure the whole suite showed: ``tests/test_sharepoint_graph.py``
    # reloads ``agents.sharepoint_tools``, which makes a new context variable;
    # an upload that set the variable it had imported was logged in full.
    import importlib

    import agents.sharepoint_tools as tools

    importlib.reload(tools)
    _loud(caplog)
    graph = FakeGraph()
    out = await _upload(sharepoint_toolset(UPLOAD, http=graph.client(), clock=lambda: NOW))
    assert out["file_name"] == FILE
    _no_folder_in(caplog)
    assert "/drives" in caplog.text


# --- at most MAX_RUN_UPLOADS uploads per run ---------------------------------------

def test_the_budget_is_three_uploads_per_run():
    assert upload.MAX_RUN_UPLOADS == 3
    assert "upload_budget" in upload.ERROR_CODES


async def test_a_fourth_upload_of_one_run_is_refused_before_anything_is_sent():
    graph = FakeGraph()
    toolset = _toolset(graph)
    for _ in range(3):
        assert "file_name" in await _upload(toolset, run_id="r1")
    sent = len(graph.requests)
    out = await _upload(toolset, run_id="r1")
    assert out == {"error": {
        "code": "upload_budget",
        "message": "this run already stored its workbooks; start a new run for more"}}
    assert len(graph.requests) == sent and len(graph.puts) == 3
    # Another run has its own budget.
    assert "file_name" in await _upload(toolset, run_id="r2")


async def test_the_budget_is_checked_before_the_workbook_is_built(monkeypatch):
    import agents.webchat.docgen as docgen

    toolset = _toolset(FakeGraph())
    for _ in range(3):
        await _upload(toolset, run_id="r1")
    built: list[int] = []
    real = docgen.build_xlsx
    monkeypatch.setattr(docgen, "build_xlsx", lambda sheets: built.append(1) or real(sheets))
    out = await _upload(toolset, run_id="r1", name="bad/name")
    assert out["error"]["code"] == "upload_budget" and built == []


async def test_an_unknown_outcome_consumes_the_budget():
    graph = FakeGraph(lambda r: httpx.Response(503))
    toolset = _toolset(graph)
    for _ in range(3):
        assert (await _upload(toolset, run_id="r1"))["error"]["code"] == \
            "upload_outcome_unknown"
    assert (await _upload(toolset, run_id="r1"))["error"]["code"] == "upload_budget"
    assert len(graph.puts) == 3


@pytest.mark.parametrize("make, kwargs", [
    (lambda: FakeGraph(), {"name": "bad/name"}),
    (lambda: FakeGraph(), {"sheets": [{"name": "S"}]}),
    (lambda: FakeGraph(folder=lambda r: httpx.Response(404)), {}),
    (lambda: FakeGraph(lambda r: httpx.Response(409)), {}),
    (lambda: FakeGraph(lambda r: httpx.Response(403)), {}),
])
async def test_a_refusal_consumes_nothing(make, kwargs):
    graph = make()
    toolset = _toolset(graph)
    for _ in range(5):
        out = await _upload(toolset, run_id="r1", **kwargs)
        assert out["error"]["code"] != "upload_budget"
    # The run can still store its three workbooks.
    graph.put, graph.folder = None, None
    for _ in range(3):
        assert "file_name" in await _upload(toolset, run_id="r1")
    assert (await _upload(toolset, run_id="r1"))["error"]["code"] == "upload_budget"


async def test_a_refusal_before_the_put_consumes_nothing_too_large(monkeypatch):
    toolset = _toolset(FakeGraph())
    monkeypatch.setattr(upload, "MAX_UPLOAD_BYTES", 10)
    for _ in range(4):
        assert (await _upload(toolset, run_id="r1"))["error"]["code"] == "too_large"
    monkeypatch.undo()
    for _ in range(3):
        assert "file_name" in await _upload(toolset, run_id="r1")


async def test_a_destination_failure_consumes_nothing():
    from agents.destination import DestinationError

    class Broken(httpx.Auth):
        async def async_auth_flow(self, request):
            raise DestinationError("no destination")
            yield request  # pragma: no cover

    toolset = _toolset(FakeGraph(), auth=Broken())
    for _ in range(4):
        assert (await _upload(toolset, run_id="r1"))["error"]["code"] == "destination_error"


async def test_a_call_without_a_run_id_shares_one_bucket_and_the_table_is_bounded(
        monkeypatch):
    graph = FakeGraph()
    toolset = _toolset(graph)
    for _ in range(3):
        assert "file_name" in await _upload(toolset, run_id=None)
    assert (await _upload(toolset, run_id=None))["error"]["code"] == "upload_budget"
    monkeypatch.setattr(upload, "MAX_RUN_BUDGETS", 4)
    for run in ("a", "b", "c", "d", "e"):
        await _upload(toolset, run_id=run)
    # The oldest entries (the shared bucket among them) were dropped.
    assert "file_name" in await _upload(toolset, run_id=None)


async def test_a_budget_is_dropped_an_hour_after_its_last_use(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(upload, "_monotonic", lambda: clock[0])
    toolset = _toolset(FakeGraph())
    for _ in range(3):
        await _upload(toolset, run_id="r1")
    clock[0] += upload.RUN_BUDGET_SECONDS - 1
    assert (await _upload(toolset, run_id="r1"))["error"]["code"] == "upload_budget"
    clock[0] += upload.RUN_BUDGET_SECONDS + 1
    assert "file_name" in await _upload(toolset, run_id="r1")


async def test_two_uploads_of_one_run_at_once_cannot_pass_the_budget_together():
    import asyncio

    graph = FakeGraph()
    toolset = _toolset(graph)
    outs = await asyncio.gather(*(_upload(toolset, run_id="r1") for _ in range(6)))
    assert sum("file_name" in o for o in outs) == 3
    assert sum(o.get("error", {}).get("code") == "upload_budget" for o in outs) == 3
    assert len(graph.puts) == 3


def test_the_budget_refusal_has_its_activity_line():
    err = {"error": {"code": "upload_budget", "message": "m"}}
    assert activity_summary("upload_workbook", err) == "error: upload_budget"
    assert activity_summary("sharepoint_upload_workbook", err) == "error: upload_budget"


def test_the_upload_reads_the_folder_through_the_public_library_method():
    source = inspect.getsource(upload)
    assert "._get(" not in source and "_downloading" not in source
