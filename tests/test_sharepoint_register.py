"""``update_register`` of ``builtin:sharepoint``: one shared Excel register,
read, merged and written back over the version that was read.

No network, no tenant required: Microsoft Graph and the download host are
``httpx.MockTransport``s around one in-memory file (:class:`FakeLibrary`).

Run:  python -m pytest tests/test_sharepoint_register.py
"""

from __future__ import annotations

import asyncio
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
from openpyxl import load_workbook  # noqa: E402

import agents.sharepoint_register as register  # noqa: E402
from agents.document_shelf import DocumentShelf, ShelvedDocument  # noqa: E402
from agents.sharepoint_register_book import merge  # noqa: E402
from agents.sharepoint_tools import activity_summary, sharepoint_toolset  # noqa: E402
from agents.sharepoint_views import register_config  # noqa: E402
from tests.sharepoint_helpers import SITE, VIEWS  # noqa: E402

MARKER = "zz-planted-marker-zz"
FOLDER = "Reports/RFP 2026"
REG_DIR = "General/Registers"
REG_NAME = "Supplier register.xlsx"
REG_PATH = f"{REG_DIR}/{REG_NAME}"
DOCS = "General/Supplier documents"
REGISTER = {"path": REG_PATH, "sheet": "Suppliers", "key": ["Event id", "Supplier"],
            "columns": ["Event id", "Supplier", "Status"], "manual_columns": ["Comment"]}
ENTRY = {"site": SITE, "library": "Documents", "upload_folder": FOLDER,
         "allow_upload": True, "destination": "GRAPH", "register": REGISTER}
CFG = register_config(ENTRY)
NOW = datetime(2026, 12, 17, 9, 30, 0, tzinfo=timezone.utc)
DRIVE = "/v1.0/drives/b!drive1"
ITEM_PATH = f"{DRIVE}/root:/{REG_PATH}"
DIR_PATH = f"{DRIVE}/root:/{REG_DIR}"
DOCS_PATH = f"{DRIVE}/root:/{DOCS}"
UPDATE_PATH = f"{DRIVE}/items/R1/content"
CREATE_PATH = f"{DRIVE}/items/D1:/{REG_NAME}:/content"
DOWNLOAD = "https://example.sharepoint.com/sites/planning/_layouts/15/download.aspx"
WEB_URL = "https://example.sharepoint.com/sites/planning/General/Registers/x.xlsx"
EXAMPLE = {"Event id": "Doc100", "Supplier": f"Example Ltd {MARKER}", "Status": "complete"}
SAMPLE = {"Event id": "Doc100", "Supplier": "Sample plc", "Status": "missing form"}


def _rows_of(data: bytes) -> list[tuple]:
    ws = load_workbook(io.BytesIO(data))["Suppliers"]
    return [tuple(c.value for c in row) for row in ws.iter_rows()]


def _with_comment(data: bytes, supplier: str, comment: str) -> bytes:
    """What a person does in Excel: a text in the manual column of one row."""
    wb = load_workbook(io.BytesIO(data))
    ws = wb["Suppliers"]
    for row in ws.iter_rows(min_row=2):
        if row[1].value == supplier:
            row[4].value = comment
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _book(*rows: dict) -> bytes:
    return merge(None, CFG, list(rows), NOW).data


class FakeLibrary:
    """One register file in one library, behind Graph and a download host.

    ``file`` is the current content (``None``: no such file), ``etag`` its
    version; every write moves it, as Graph does. ``on_put`` runs before a
    PUT is judged (another writer, a lock); ``put`` answers it instead when
    set (``None``: Graph's own rules)."""

    def __init__(self, file: bytes | None = None, *, put=None, on_put=None,
                 item: dict | None = None, download=None) -> None:
        self.file = file
        self.version = 1
        self.put = put
        self.on_put = on_put
        self.item = item or {}
        self.download = download
        self.locked = False
        self.requests: list[httpx.Request] = []
        self.downloads: list[httpx.Request] = []
        # Item reads, downloads and writes in the order they happened.
        self.events: list[str] = []

    @property
    def etag(self) -> str:
        return f'"{{AB12-CD34}},{self.version}"'

    @property
    def puts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "PUT"]

    @property
    def item_gets(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "GET" and r.url.path == ITEM_PATH]

    def write(self, data: bytes) -> None:
        self.file = data
        self.version += 1

    def _item(self, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json={
            "id": "R1", "name": REG_NAME, "eTag": self.etag, "size": len(self.file or b""),
            "file": {"mimeType": "x"}, "webUrl": WEB_URL,
            "@microsoft.graph.downloadUrl": f"{DOWNLOAD}?tempauth={MARKER}", **self.item})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/sites/example.sharepoint.com:/sites/planning":
            return httpx.Response(200, json={"id": "example.sharepoint.com,g1,g2"})
        if request.method == "GET" and path == "/v1.0/sites/example.sharepoint.com,g1,g2/drives":
            return httpx.Response(200, json={"value": [{"id": "b!drive1", "name": "Documents"}]})
        if request.method == "GET" and path == ITEM_PATH:
            self.events.append("ITEM")
            if self.file is None:
                return httpx.Response(404, json={"error": {"message": MARKER}})
            return self._item()
        if request.method == "GET" and path == DIR_PATH:
            return httpx.Response(200, json={"id": "D1", "folder": {"childCount": 1}})
        if request.method == "GET" and path == f"{DRIVE}/root:/{FOLDER}":
            return httpx.Response(200, json={"id": "F1", "folder": {"childCount": 0}})
        if request.method == "GET" and path == DOCS_PATH:
            return httpx.Response(200, json={"id": "P1", "folder": {"childCount": 0}})
        if request.method == "PUT":
            self.events.append("PUT")
            if self.on_put is not None:
                self.on_put(self, request)
            if self.put is not None:
                return self.put(request)
            return self._judge(request)
        return httpx.Response(404, json={"error": {"message": MARKER}})

    def _judge(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == UPDATE_PATH:
            if self.locked:
                return httpx.Response(423, json={"error": {"message": MARKER}})
            if self.file is None:
                return httpx.Response(404, json={"error": {"message": MARKER}})
            if request.headers.get("If-Match") != self.etag:
                # Graph's own answer: code notAllowed, content untouched.
                return httpx.Response(412, json={"error": {"code": "notAllowed",
                                                           "message": MARKER}})
            self.write(request.content)
            return self._item()
        if path == CREATE_PATH:
            if request.url.params.get("@microsoft.graph.conflictBehavior") != "fail":
                return httpx.Response(400)
            if self.file is not None:
                return httpx.Response(409, json={"error": {"message": MARKER}})
            self.write(request.content)
            return self._item(201)
        if path.startswith(f"{DRIVE}/items/P1:/"):
            return httpx.Response(201, json={"name": "x.pdf", "size": 3, "webUrl": WEB_URL})
        return httpx.Response(404)

    def serve_download(self, request: httpx.Request) -> httpx.Response:
        self.downloads.append(request)
        self.events.append("DOWNLOAD")
        if self.download is not None:
            return self.download(request)
        return httpx.Response(200, content=self.file or b"")

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://graph.microsoft.com",
                                 headers={"Authorization": "Bearer graph-token"},
                                 transport=httpx.MockTransport(self.handler))


def _toolset(lib: FakeLibrary, config: dict | None = None, *, shelf=None):
    return sharepoint_toolset(config or ENTRY, http=lib.client(), clock=lambda: NOW,
                              download_transport=httpx.MockTransport(lib.serve_download),
                              shelf=shelf)


_RUNS = itertools.count()


async def _update(toolset, rows=None, *, run_id: str | None = ""):
    run = f"run-{next(_RUNS)}" if run_id == "" else run_id
    return await toolset.tools["update_register"].function(
        SimpleNamespace(run_id=run), rows=[EXAMPLE, SAMPLE] if rows is None else rows)


def _loud(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore", "agents.sharepoint_tools", "agents.sharepoint_upload",
                 "agents.sharepoint_register", "agents.sharepoint_documents"):
        caplog.set_level(logging.DEBUG, logger=name)


def _quiet(caplog, out) -> None:
    """Nothing of the path, a supplier, a cell or Graph's text leaves."""
    text = json.dumps(out) + caplog.text
    for secret in (MARKER, "Example Ltd", "Sample plc", "Registers", "Supplier register",
                   "General"):
        assert secret not in text, secret


# --- registration ---------------------------------------------------------------

def test_a_register_replaces_upload_workbook():
    assert set(_toolset(FakeLibrary()).tools) == {"update_register", "check_register"}


def test_a_register_with_a_workbook_keeps_the_readers():
    config = {**ENTRY, "path": "Team/Planning 2026.xlsx", "views": VIEWS}
    assert set(_toolset(FakeLibrary(), config).tools) == {
        "read_table", "read_calendar", "update_register", "check_register"}


def test_a_register_with_a_shelf_also_stores_documents():
    tools = _toolset(FakeLibrary(), shelf=DocumentShelf()).tools
    assert set(tools) == {"update_register", "check_register", "upload_document"}


def test_an_entry_without_the_keys_is_unchanged():
    plain = {k: v for k, v in ENTRY.items() if k != "register"}
    tools = _toolset(FakeLibrary(), plain).tools
    assert set(tools) == {"upload_workbook"}
    params = tools["upload_workbook"].function_schema.json_schema["properties"]
    assert set(params) == {"name", "sheets"}


def test_the_description_names_the_columns_the_key_and_what_not_to_send():
    tool = _toolset(FakeLibrary()).tools["update_register"]
    text = tool.description or ""
    for name in ("Event id", "Supplier", "Status"):
        assert f'"{name}"' in text
    assert "Comment" in text and "Reviewed at (UTC)" in text
    assert "one call" in text
    assert "upload_outcome_unknown" in text and "register_gone" in text
    assert "as TEXT" in text and "leading zeros count" in text
    assert "null or an empty text empties a cell" in text
    assert set(tool.function_schema.json_schema["properties"]) == {"rows"}


def test_the_description_names_each_identifier_column_as_a_plain_id():
    ids = {**ENTRY, "register": {**REGISTER, "identifier_columns": ["Event id"]}}
    text = _toolset(FakeLibrary(), ids).tools["update_register"].description or ""
    assert '"Event id" holds a plain identifier' in text
    assert "letters, digits, _ . -" in text
    assert "never a review key with @" in text
    # Without the key the description says nothing of identifiers.
    plain = _toolset(FakeLibrary()).tools["update_register"].description or ""
    assert "plain identifier" not in plain


# --- create ---------------------------------------------------------------------

async def test_a_missing_register_is_created_in_its_folder_never_replacing_one():
    lib = FakeLibrary()
    out = await _update(_toolset(lib))
    assert out == {"rows_written": 2, "added": 2, "updated": 0, "total_rows": 2,
                   "unchanged": False, "web_url": WEB_URL}
    [put] = lib.puts
    assert put.url.path == CREATE_PATH
    assert put.url.params["@microsoft.graph.conflictBehavior"] == "fail"
    assert "If-Match" not in put.headers
    rows = _rows_of(lib.file)
    assert rows[0] == ("Event id", "Supplier", "Status", "Reviewed at (UTC)", "Comment")
    assert [r[1] for r in rows[1:]] == [EXAMPLE["Supplier"], "Sample plc"]


async def test_a_missing_folder_is_never_created():
    lib = FakeLibrary()
    base = lib.handler

    def handler(request):
        if request.url.path == DIR_PATH:
            lib.requests.append(request)
            return httpx.Response(404, json={"error": {"message": MARKER}})
        return base(request)

    lib.handler = handler
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "folder_not_found"
    assert lib.puts == []


async def test_a_create_that_somebody_beat_goes_round_and_updates():
    lib = FakeLibrary()

    def other_first(lib_, request):
        if request.url.path == CREATE_PATH and lib_.file is None:
            lib_.write(_with_comment(_book({**SAMPLE, "Status": "old"}), "Sample plc", "call"))

    lib.on_put = other_first
    out = await _update(_toolset(lib))
    assert out["added"] == 1 and out["updated"] == 1 and out["total_rows"] == 2
    assert [p.url.path for p in lib.puts] == [CREATE_PATH, UPDATE_PATH]
    rows = {r[1]: r for r in _rows_of(lib.file)[1:]}
    assert rows["Sample plc"][2] == "missing form" and rows["Sample plc"][4] == "call"


async def test_a_register_at_the_library_root_is_created_there():
    config = {**ENTRY, "register": {**REGISTER, "path": REG_NAME}}
    lib = FakeLibrary()
    base = lib.handler

    def handler(request):
        path = request.url.path
        if request.method == "GET" and path == f"{DRIVE}/root:/{REG_NAME}":
            lib.requests.append(request)
            return httpx.Response(404)
        if request.method == "GET" and path == f"{DRIVE}/root":
            lib.requests.append(request)
            return httpx.Response(200, json={"id": "D1", "folder": {"childCount": 3}})
        return base(request)

    lib.handler = handler
    out = await _update(_toolset(lib, config))
    assert out["added"] == 2
    assert [p.url.path for p in lib.puts] == [CREATE_PATH]


# --- update ---------------------------------------------------------------------

async def test_an_update_writes_over_the_version_it_read():
    lib = FakeLibrary(_with_comment(_book({**SAMPLE, "Status": "old"}), "Sample plc", "keep"))
    etag = lib.etag
    out = await _update(_toolset(lib))
    assert out == {"rows_written": 2, "added": 1, "updated": 1, "total_rows": 2,
                   "unchanged": False, "web_url": WEB_URL}
    [put] = lib.puts
    assert put.url.path == UPDATE_PATH
    assert put.headers["If-Match"] == etag
    assert "conflictBehavior" not in str(put.url)
    rows = {r[1]: r for r in _rows_of(lib.file)[1:]}
    assert rows["Sample plc"][2] == "missing form" and rows["Sample plc"][4] == "keep"


async def test_nothing_changed_means_no_write():
    lib = FakeLibrary(_book(EXAMPLE, SAMPLE))
    out = await _update(_toolset(lib))
    assert out == {"rows_written": 2, "added": 0, "updated": 2, "total_rows": 2,
                   "unchanged": True, "web_url": WEB_URL}
    assert lib.puts == []


async def test_every_call_reads_the_item_afresh():
    lib = FakeLibrary(_book(SAMPLE))
    toolset = _toolset(lib)
    await _update(toolset)
    first = lib.etag
    await _update(toolset, [{**SAMPLE, "Status": "again"}])
    assert len(lib.item_gets) == 2 and len(lib.downloads) == 2
    assert lib.puts[1].headers["If-Match"] == first


async def test_two_writers_lose_nothing():
    """Another writer saves between our read and our write: 412, nothing of
    ours lands; the next round reads their version and keeps their row and
    their comment."""
    lib = FakeLibrary(_book({**SAMPLE, "Status": "old"}))

    def other(lib_, request):
        if len(lib_.puts) == 1:
            theirs = merge(lib_.file, CFG, [{"Event id": "Doc200", "Supplier": "Other AG",
                                             "Status": "complete"}], NOW).data
            lib_.write(_with_comment(_with_comment(theirs, "Other AG", "theirs"),
                                     "Sample plc", "noted"))

    lib.on_put = other
    out = await _update(_toolset(lib))
    assert out["total_rows"] == 3 and out["added"] == 1 and out["updated"] == 1
    assert [p.url.path for p in lib.puts] == [UPDATE_PATH, UPDATE_PATH]
    assert len(lib.item_gets) == 2 and len(lib.downloads) == 2
    rows = {r[1]: r for r in _rows_of(lib.file)[1:]}
    assert rows["Other AG"][2] == "complete" and rows["Other AG"][4] == "theirs"
    assert rows["Sample plc"][2] == "missing form" and rows["Sample plc"][4] == "noted"
    assert EXAMPLE["Supplier"] in rows


async def test_a_register_changed_three_times_is_register_changed(caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(SAMPLE))
    lib.on_put = lambda lib_, request: lib_.write(lib_.file)
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "register_changed"
    assert len(lib.puts) == 3
    _quiet(caplog, out)


async def test_a_locked_register_is_register_locked_and_not_retried(caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(SAMPLE))
    lib.locked = True
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "register_locked"
    assert out["error"]["hint"]
    assert len(lib.puts) == 1
    _quiet(caplog, out)


@pytest.mark.parametrize("answer", [
    lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("timed out", request=r)),
    lambda r: (_ for _ in ()).throw(httpx.RemoteProtocolError("gone", request=r)),
    lambda r: httpx.Response(500, json={"error": {"message": MARKER}}),
    lambda r: httpx.Response(503),
    lambda r: httpx.Response(202),
    lambda r: httpx.Response(200, json={"no": "item"}),
])
async def test_an_uncertain_write_is_unknown_and_never_repeated(answer, caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(SAMPLE), put=answer)
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "upload_outcome_unknown"
    assert "same rows" in out["error"]["hint"]
    assert len(lib.puts) == 1
    _quiet(caplog, out)


async def test_an_uncertain_write_after_a_412_is_still_unknown():
    lib = FakeLibrary(_book(SAMPLE))
    calls = []

    def put(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(412)
        raise httpx.ReadTimeout("timed out", request=request)

    lib.put = put
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "upload_outcome_unknown"
    assert len(calls) == 2


async def test_a_failure_after_a_412_round_is_not_reported_as_unknown(monkeypatch):
    lib = FakeLibrary(_book(SAMPLE))
    lib.put = lambda r: httpx.Response(412)
    rounds = []
    real = register.merge

    def merge_twice(*args):
        rounds.append(1)
        if len(rounds) > 2:  # the precheck, round 1, then round 2 fails
            raise RuntimeError(MARKER)
        return real(*args)

    monkeypatch.setattr(register, "merge", merge_twice)
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "upload_failed"


@pytest.mark.parametrize("status,code", [
    (401, "graph_unauthorized"), (403, "graph_forbidden"), (429, "graph_throttled"),
    (413, "too_large"), (400, "graph_error"),
])
async def test_other_refusals_of_the_write_are_sent_once(status, code):
    lib = FakeLibrary(_book(SAMPLE), put=lambda r: httpx.Response(status))
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == code
    assert len(lib.puts) == 1


def _gone_out(out, lib) -> None:
    """``register_gone``: a certain refusal, nothing created."""
    assert out["error"]["code"] == "register_gone"
    assert "renamed" in out["error"]["hint"]
    assert lib.file is None and all(p.url.path != CREATE_PATH for p in lib.puts[1:])


async def test_a_register_gone_between_read_and_write_is_never_recreated(caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(SAMPLE))

    def gone(lib_, request):
        lib_.file = None  # renamed or moved: 404 on the item's PUT

    lib.on_put = gone
    toolset = _toolset(lib)
    out = await _update(toolset, run_id="gone1")
    _gone_out(out, lib)
    assert [p.url.path for p in lib.puts] == [UPDATE_PATH]
    _quiet(caplog, out)
    # A certain refusal, not an unknown outcome: no call of the budget used.
    lib.on_put = None
    lib.file = _book(SAMPLE)
    for status in ("a", "b", "c"):
        assert "error" not in await _update(toolset, [{**SAMPLE, "Status": status}],
                                            run_id="gone1")


async def test_a_register_gone_after_a_412_is_never_recreated():
    lib = FakeLibrary(_book(SAMPLE))

    def changed_then_gone(lib_, request):
        lib_.file = None  # the write meets an old eTag, the next read finds nothing

    calls = []

    def put(request):
        calls.append(request)
        return httpx.Response(412)

    lib.on_put = changed_then_gone
    lib.put = put
    out = await _update(_toolset(lib))
    _gone_out(out, lib)
    assert len(calls) == 1 and len(lib.item_gets) == 2


async def test_a_create_beaten_and_then_gone_is_never_recreated():
    lib = FakeLibrary()
    lib.put = lambda request: httpx.Response(409)  # somebody created it meanwhile ...
    out = await _update(_toolset(lib))  # ... and it is gone again at the next read
    _gone_out(out, lib)
    assert [p.url.path for p in lib.puts] == [CREATE_PATH]
    assert len(lib.item_gets) == 2


async def test_only_a_register_missing_at_the_first_read_is_created():
    lib = FakeLibrary()
    out = await _update(_toolset(lib))
    assert out["added"] == 2
    assert [p.url.path for p in lib.puts] == [CREATE_PATH]
    assert len(lib.item_gets) == 1


async def test_a_merge_over_the_output_cap_is_refused_before_any_write(monkeypatch):
    import agents.sharepoint_register_book as book

    assert book.MAX_OUTPUT_BYTES == 4 * 1024 * 1024
    many = [{"Event id": f"Doc{i}", "Supplier": f"Supplier {i}", "Status": "complete " * 20}
            for i in range(150)]
    lib = FakeLibrary(_book(*many))
    rows = [{**SAMPLE, "Status": "new"}]
    # Margin: the package holds its creation time, so its size moves by a byte or two.
    alone = len(merge(None, CFG, rows, NOW).data) + 1024
    assert len(merge(lib.file, CFG, rows, NOW).data) > alone + 1024
    # The rows alone pass (the check before Graph is asked); the merged file does not.
    monkeypatch.setattr(book, "MAX_OUTPUT_BYTES", alone)
    toolset = _toolset(lib)
    for _ in range(4):
        out = await _update(toolset, rows, run_id="cap")
        assert out["error"]["code"] == "too_large"
    assert lib.puts == [] and len(lib.downloads) == 4
    monkeypatch.undo()
    # No call of the budget was used.
    assert "error" not in await _update(toolset, rows, run_id="cap")


# --- refused before anything is written -----------------------------------------

@pytest.mark.parametrize("rows", [
    [], [{"Event id": "Doc1"}], [{**EXAMPLE, "Comment": "mine"}],
    [{**EXAMPLE, "Reviewed at (UTC)": "x"}], "rows", [EXAMPLE, EXAMPLE],
])
async def test_rows_outside_the_layout_are_refused_before_graph_is_asked(rows, caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(SAMPLE))
    out = await _update(_toolset(lib), rows)
    assert out["error"]["code"] == "invalid_rows"
    assert lib.requests == [] and lib.downloads == []
    _quiet(caplog, out)


async def test_a_file_of_another_layout_is_register_layout_and_not_written(caplog):
    _loud(caplog)
    other = register_config({**ENTRY, "register": {**REGISTER, "columns": [
        "Event id", "Supplier", "State"]}})
    lib = FakeLibrary(merge(None, other, [{"Event id": "1", "Supplier": "x", "State": "y"}],
                            NOW).data)
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "register_layout"
    assert lib.puts == []
    _quiet(caplog, out)


@pytest.mark.parametrize("item,code", [
    ({"@microsoft.graph.downloadUrl": "https://evil.example.com/x?tempauth=t"},
     "download_refused"),
    ({"file": None, "folder": {}}, "not_a_file"),
    ({"eTag": None}, "graph_error"),
    ({"eTag": "bad\nvalue"}, "graph_error"),
    ({"id": "../x"}, "graph_error"),
    ({"size": 50 * 1024 * 1024}, "too_large"),
])
async def test_an_item_that_cannot_be_written_safely_is_refused(item, code):
    lib = FakeLibrary(_book(SAMPLE), item=item)
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == code
    assert lib.puts == []


async def test_a_failed_download_writes_nothing():
    lib = FakeLibrary(_book(SAMPLE), download=lambda r: httpx.Response(500))
    out = await _update(_toolset(lib))
    assert out["error"]["code"] == "download_failed"
    assert lib.puts == []


async def test_the_download_carries_no_credential():
    lib = FakeLibrary(_book(SAMPLE))
    await _update(_toolset(lib))
    [download] = lib.downloads
    assert "Authorization" not in download.headers


async def test_a_web_url_off_the_site_host_is_not_passed_on():
    lib = FakeLibrary(_book(SAMPLE), item={"webUrl": "https://evil.example.com/x"})
    out = await _update(_toolset(lib))
    assert out["web_url"] is None


async def test_nothing_of_the_file_reaches_the_log(caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(SAMPLE))
    out = await _update(_toolset(lib))
    assert "error" not in out
    out.pop("web_url")
    _quiet(caplog, out)


# --- one at a time, three per run -----------------------------------------------

async def test_two_calls_at_once_take_turns():
    lib = FakeLibrary(_book(SAMPLE))
    toolset = _toolset(lib)
    a, b = await asyncio.gather(
        _update(toolset, [{**SAMPLE, "Status": "a"}]),
        _update(toolset, [{**SAMPLE, "Status": "b"}]))
    assert "error" not in a and "error" not in b
    kinds = [r.method if r.url.path != ITEM_PATH else "ITEM" for r in lib.requests
             if r.method == "PUT" or r.url.path == ITEM_PATH]
    assert kinds == ["ITEM", "PUT", "ITEM", "PUT"]


def test_the_budget_is_three_updates_per_run():
    assert register.MAX_RUN_UPDATES == 3


async def test_a_fourth_update_of_one_run_is_refused_before_anything_is_sent():
    lib = FakeLibrary(_book(SAMPLE))
    toolset = _toolset(lib)
    for status in ("a", "b", "c"):
        assert "error" not in await _update(toolset, [{**SAMPLE, "Status": status}],
                                            run_id="r1")
    before = len(lib.requests)
    out = await _update(toolset, [{**SAMPLE, "Status": "d"}], run_id="r1")
    assert out["error"]["code"] == "upload_budget"
    assert len(lib.requests) == before


async def test_a_refusal_before_anything_is_sent_costs_nothing():
    lib = FakeLibrary(_book(SAMPLE))
    toolset = _toolset(lib)
    for _ in range(4):
        assert (await _update(toolset, [], run_id="r2"))["error"]["code"] == "invalid_rows"
    lib.locked = True
    for _ in range(4):
        out = await _update(toolset, [{**SAMPLE, "Status": "x"}], run_id="r2")
        assert out["error"]["code"] == "register_locked"
    lib.locked = False
    assert "error" not in await _update(toolset, [{**SAMPLE, "Status": "x"}], run_id="r2")


async def test_an_unknown_outcome_consumes_the_budget():
    lib = FakeLibrary(_book(SAMPLE), put=lambda r: httpx.Response(503))
    toolset = _toolset(lib)
    for _ in range(3):
        await _update(toolset, run_id="r3")
    out = await _update(toolset, run_id="r3")
    assert out["error"]["code"] == "upload_budget"


# --- documents folder -------------------------------------------------------------

def _shelf() -> DocumentShelf:
    shelf = DocumentShelf()
    shelf.put(ShelvedDocument(event_id="Doc100", supplier="S1", document_id="d0a1",
                              data=b"%PDF-1.7\nx\n%%EOF\n", media_type="application/pdf",
                              file_name="Offer.pdf", supplier_name="Example Ltd"))
    return shelf


async def _store(toolset):
    return await toolset.tools["upload_document"].function(
        SimpleNamespace(run_id="docs"), event_id="Doc100", supplier="S1", document_id="d0a1")


async def test_pdfs_go_to_the_documents_folder_when_one_is_set():
    lib = FakeLibrary()
    out = await _store(_toolset(lib, {**ENTRY, "documents_folder": DOCS}, shelf=_shelf()))
    assert out["stored"] is True
    [put] = lib.puts
    assert put.url.path.startswith(f"{DRIVE}/items/P1:/Doc100_Example Ltd_Offer_d0a1.pdf")


async def test_pdfs_go_to_the_upload_folder_without_a_documents_folder():
    lib = FakeLibrary()
    base = lib.handler

    def handler(request):
        if request.method == "PUT" and request.url.path.startswith(f"{DRIVE}/items/F1:/"):
            lib.requests.append(request)
            return httpx.Response(201, json={"name": "x.pdf", "size": 3})
        return base(request)

    lib.handler = handler
    plain = {k: v for k, v in ENTRY.items() if k != "register"}
    out = await _store(_toolset(lib, plain, shelf=_shelf()))
    assert out["stored"] is True
    assert lib.puts[0].url.path.startswith(f"{DRIVE}/items/F1:/")


# --- what a run keeps -------------------------------------------------------------

@pytest.mark.parametrize("tool", ["update_register", "sharepoint_update_register",
                                  "sharepoint_0_update_register"])
def test_the_activity_line_is_counts_only(tool):
    ok = {"rows_written": 3, "added": 1, "updated": 2, "total_rows": 9, "unchanged": False,
          "web_url": WEB_URL}
    assert activity_summary(tool, ok) == "update_register: 1 added, 2 updated"
    assert activity_summary(tool, {**ok, "added": 0, "updated": 3, "unchanged": True}) \
        == "update_register: 0 added, 3 updated, unchanged"
    err = {"error": {"code": "register_changed", "message": "m"}}
    assert activity_summary(tool, err) == "error: register_changed"
    assert activity_summary("other_update_register", ok) is None


@pytest.mark.parametrize("tool", ["update_register", "sharepoint_update_register",
                                  "sharepoint_2_update_register"])
def test_the_argument_preview_is_the_number_of_rows(tool):
    from agents.run_activity import redact_args

    args = {"rows": [EXAMPLE, SAMPLE], "extra": MARKER}
    assert redact_args(tool, args) == {"rows": 2}
    assert redact_args(tool, json.dumps(args)) == {"rows": 2}
    assert redact_args(tool, {"rows": MARKER}) == {}
    assert redact_args(tool, f"not json {MARKER}") == f"<{len('not json ' + MARKER)} chars>"
    assert redact_args(tool, None) is None


def test_the_abap_assistant_denies_the_update():
    from agents.ide.readonly import READONLY_POLICY

    assert "update_register" not in READONLY_POLICY


def test_every_code_is_listed():
    assert {"register_changed", "register_locked", "register_layout", "invalid_rows",
            "register_gone",
            "upload_outcome_unknown", "upload_budget"} <= register.ERROR_CODES


# --- check_register ---------------------------------------------------------------

async def _check(toolset, *, run_id: str | None = ""):
    run = f"run-{next(_RUNS)}" if run_id == "" else run_id
    return await toolset.tools["check_register"].function(SimpleNamespace(run_id=run))


def _note_on(data: bytes) -> bytes:
    from openpyxl.comments import Comment

    wb = load_workbook(io.BytesIO(data))
    wb["Suppliers"]["E2"].comment = Comment(MARKER, "someone")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _with_folder(lib: FakeLibrary, path: str, answer) -> None:
    base = lib.handler

    def handler(request):
        if request.method == "GET" and request.url.path == path:
            lib.requests.append(request)
            return answer(request)
        return base(request)

    lib.handler = handler


def test_check_register_takes_no_argument():
    tool = _toolset(FakeLibrary()).tools["check_register"]
    assert tool.function_schema.json_schema.get("properties", {}) == {}
    assert "register_layout" in (tool.description or "")


async def test_an_existing_register_is_checked_without_a_write(caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(EXAMPLE, SAMPLE))
    out = await _check(_toolset(lib))
    assert out == {"ok": True, "exists": True, "total_rows": 2}
    assert lib.puts == [] and len(lib.item_gets) == 1 and len(lib.downloads) == 1
    assert "Authorization" not in lib.downloads[0].headers
    _quiet(caplog, out)


async def test_a_missing_register_is_fine_when_its_folder_is_there():
    lib = FakeLibrary()
    out = await _check(_toolset(lib))
    assert out == {"ok": True, "exists": False, "total_rows": 0}
    assert [r.url.path for r in lib.requests if r.url.path == DIR_PATH] == [DIR_PATH]
    assert lib.puts == []


async def test_a_missing_register_in_a_missing_folder_is_folder_not_found():
    lib = FakeLibrary()
    _with_folder(lib, DIR_PATH, lambda r: httpx.Response(404, json={"error": MARKER}))
    out = await _check(_toolset(lib))
    assert out["error"]["code"] == "folder_not_found"
    assert lib.puts == []


@pytest.mark.parametrize("answer", [
    lambda r: httpx.Response(404, json={"error": {"message": MARKER}}),
    lambda r: httpx.Response(200, json={"id": "P1", "file": {}}),
])
@pytest.mark.parametrize("file", [None, "book"])
async def test_a_missing_documents_folder_is_reported(answer, file, caplog):
    _loud(caplog)
    lib = FakeLibrary(_book(SAMPLE) if file else None)
    _with_folder(lib, DOCS_PATH, answer)
    out = await _check(_toolset(lib, {**ENTRY, "documents_folder": DOCS}))
    assert out["error"]["code"] == "documents_folder_not_found"
    assert out["error"]["hint"]
    assert lib.puts == []
    _quiet(caplog, out)


async def test_a_documents_folder_that_is_there_is_fine():
    lib = FakeLibrary(_book(SAMPLE))
    out = await _check(_toolset(lib, {**ENTRY, "documents_folder": DOCS}))
    assert out == {"ok": True, "exists": True, "total_rows": 1}
    assert any(r.url.path == DOCS_PATH for r in lib.requests)


async def test_without_a_documents_folder_none_is_read():
    lib = FakeLibrary(_book(SAMPLE))
    await _check(_toolset(lib))
    assert not any(r.url.path in (DOCS_PATH, f"{DRIVE}/root:/{FOLDER}") for r in lib.requests)


async def test_a_note_is_register_layout_with_the_same_hint_as_the_update(caplog):
    _loud(caplog)
    lib = FakeLibrary(_note_on(_book(SAMPLE)))
    toolset = _toolset(lib)
    checked = await _check(toolset)
    updated = await _update(toolset)
    assert checked["error"]["code"] == updated["error"]["code"] == "register_layout"
    assert checked["error"] == updated["error"]
    assert 'use the "Comment" column' in checked["error"]["hint"]
    assert lib.puts == []
    _quiet(caplog, checked)


@pytest.mark.parametrize("item,code", [
    ({"@microsoft.graph.downloadUrl": "https://evil.example.com/x?tempauth=t"},
     "download_refused"),
    ({"file": None, "folder": {}}, "not_a_file"),
    ({"size": 50 * 1024 * 1024}, "too_large"),
])
async def test_check_refuses_what_the_update_refuses(item, code):
    lib = FakeLibrary(_book(SAMPLE), item=item)
    assert (await _check(_toolset(lib)))["error"]["code"] == code


async def test_an_unexpected_error_is_read_failed_by_class(monkeypatch, caplog):
    _loud(caplog)

    def boom(*args):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(register, "check_file", boom)
    out = await _check(_toolset(FakeLibrary(_book(SAMPLE))))
    assert out["error"]["code"] == "read_failed"
    _quiet(caplog, out)


async def test_check_uses_nothing_of_the_update_budget():
    lib = FakeLibrary(_book(SAMPLE))
    toolset = _toolset(lib)
    for _ in range(5):
        assert (await _check(toolset, run_id="chk"))["ok"] is True
    for status in ("a", "b", "c"):
        assert "error" not in await _update(toolset, [{**SAMPLE, "Status": status}],
                                            run_id="chk")


async def test_check_and_update_take_turns():
    """A check asked for while an update holds the register waits for it."""
    lib = FakeLibrary(_book(SAMPLE))
    toolset = _toolset(lib)
    started = []

    def download(request):
        if not started:  # inside the update: between its read and its write
            started.append(asyncio.get_running_loop().create_task(_check(toolset)))
        return httpx.Response(200, content=lib.file)

    lib.download = download
    a = await _update(toolset, [{**SAMPLE, "Status": "a"}])
    b = await started[0]
    assert "error" not in a and b == {"ok": True, "exists": True, "total_rows": 1}
    assert lib.events == ["ITEM", "DOWNLOAD", "PUT", "ITEM", "DOWNLOAD"]


@pytest.mark.parametrize("tool", ["check_register", "sharepoint_check_register",
                                  "sharepoint_1_check_register"])
def test_the_check_activity_line_is_counts_only(tool):
    assert activity_summary(tool, {"ok": True, "exists": True, "total_rows": 7}) \
        == "check_register: 7 rows"
    assert activity_summary(tool, {"ok": True, "exists": False, "total_rows": 0}) \
        == "check_register: no file yet"
    err = {"error": {"code": "register_layout", "message": "m", "hint": "h"}}
    assert activity_summary(tool, err) == "error: register_layout"
    assert activity_summary("other_check_register", {"ok": True}) is None


def test_the_abap_assistant_denies_the_check():
    from agents.ide.readonly import READONLY_POLICY

    assert "check_register" not in READONLY_POLICY


def test_the_check_codes_are_listed():
    assert "documents_folder_not_found" in register.ERROR_CODES
