"""The SharePoint read tools of the connector type ``sharepoint``
(``agents/connectors/graph_files.py``) and the credential-free download
(``agents/connectors/graph_files_download.py``), on two
``httpx.MockTransport``s: one stands in for Microsoft Graph, one for the
pre-authenticated download host.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_graph_files.py -q
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.connectors import files_contract as fc  # noqa: E402
from agents.connectors import graph_files as gf  # noqa: E402
from agents.connectors import graph_files_download as gfd  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.webchat import uploads  # noqa: E402

HOST = "contoso.sharepoint.com"
SITE = f"https://{HOST}/sites/finance"
OTHER_SITE = f"https://{HOST}/sites/hr"
DRIVE = "b!drive-AbC_1"
ITEM = "01ITEMABC"
FILE_ID = f"{DRIVE}:{ITEM}"
# What a file, a site or Graph holds: never in a log line or an error.
FILE_NAME = "plan-marker-name-4411.docx"
FILE_TEXT = "marker-text-9902"
TOKEN = "tempauth-SECRET-7781"
DOWNLOAD = f"https://{HOST}/sites/finance/_layouts/15/download.aspx?UniqueId=u1&tempauth={TOKEN}"
WEB_URL = f"{SITE}/Shared%20Documents/{FILE_NAME}"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _Raising(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover


class Bearer(httpx.Auth):
    def auth_flow(self, request):
        request.headers["Authorization"] = "Bearer token-alice"
        yield request


class FakeGraph:
    """Routes by method and the path below /v1.0 (query ignored); records
    every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Any]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, *answers: Any) -> None:
        self.routes[(method, path)] = list(answers)

    def sent(self, method: str, path: str | None = None) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method
                and (path is None or r.url.raw_path.decode().split("?")[0] == "/v1.0" + path)]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0].removeprefix("/v1.0")
        answers = self.routes.get((request.method, path))
        if not answers:
            return httpx.Response(404, stream=_Raising())
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, int):
            return httpx.Response(answer, stream=_Raising())
        status, body = answer
        return httpx.Response(status, json=body)


class FakeDownload:
    """The download host: answers by full URL; records every request."""

    def __init__(self) -> None:
        self.files: dict[str, Any] = {}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.files.get(str(request.url))
        if answer is None:
            return httpx.Response(404, stream=_Raising())
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, content=answer)


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(gh, "sleep", no_sleep)
    return fake


@pytest.fixture
def dl(monkeypatch) -> FakeDownload:
    fake = FakeDownload()
    monkeypatch.setattr(gfd, "DOWNLOAD_TRANSPORT", httpx.MockTransport(fake.handler))
    return fake


def ctx(**config: Any) -> SimpleNamespace:
    closers: list[Any] = []
    return SimpleNamespace(config={"tenant": "example.com", "client_id": "0" * 8, **config},
                           sign_in_key="connector:microsoft:k", owner="alice",
                           closers=closers, on_close=closers.append)


def tools(**config: Any) -> gf.FilesTools:
    return gf.FilesTools(gh.GraphClient(Bearer()), ctx(**config))


RUN = SimpleNamespace(run_id="run-1")


def code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


def item(name: str = FILE_NAME, *, size: int | None = 1000, folder: bool = False,
         web_url: str | None = WEB_URL, download: str | None = DOWNLOAD,
         etag: str = '"{0000},1"') -> dict[str, Any]:
    data: dict[str, Any] = {"id": ITEM, "name": name, "eTag": etag,
                            "parentReference": {"driveId": DRIVE}}
    if size is not None:
        data["size"] = size
    if web_url is not None:
        data["webUrl"] = web_url
    if folder:
        data["folder"] = {"childCount": 2}
    else:
        data["file"] = {"mimeType": "application/octet-stream"}
        if download is not None:
            data["@microsoft.graph.downloadUrl"] = download
    return data


ITEM_PATH = f"/drives/{DRIVE}/items/{ITEM}"


def docx(paragraphs: list[str]) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f"<w:body>{body}</w:body></w:document>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def xlsx(rows: list[list[Any]]) -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "Budget"
    for row in rows:
        sheet.append(row)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def serve(graph: FakeGraph, dl: FakeDownload, data: bytes, **kw: Any) -> None:
    graph.on("GET", ITEM_PATH, (200, item(size=len(data), **kw)))
    dl.files[DOWNLOAD] = data


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
def test_toolset_registers_the_four_read_tools():
    c = ctx()
    toolset = gf.build_toolset(c)
    assert set(toolset.tools) == {fc.SEARCH, fc.LIST_SITES, fc.LIST_FOLDER, fc.READ,
                                  fc.READ_PAGE}
    for tool in toolset.tools.values():
        assert tool.description.endswith(fc.DATA_NOTE)
    assert toolset.tools[fc.READ].takes_ctx is True
    assert toolset.tools[fc.SEARCH].takes_ctx is False
    assert len(c.closers) == 1  # the Graph client closes with the turn


def test_the_type_builds_this_module():
    from agents.connectors.types import TYPES

    toolset = TYPES["sharepoint"].build_toolset(ctx())
    assert fc.READ in toolset.tools


# ---------------------------------------------------------------------------
# files_search
# ---------------------------------------------------------------------------
def hit(name: str, web_url: str, *, drive: str = DRIVE, iid: str = "01HIT", folder: bool = False,
        summary: str = "the <c0>budget</c0> plan<ddd/>") -> dict[str, Any]:
    resource: dict[str, Any] = {
        "@odata.type": "#microsoft.graph.driveItem", "id": iid, "name": name,
        "webUrl": web_url, "size": 42, "lastModifiedDateTime": "2026-12-20T09:00:00Z",
        "lastModifiedBy": {"user": {"displayName": "Bob"}},
        "parentReference": {"driveId": drive}}
    resource["folder" if folder else "file"] = {}
    return {"hitId": iid, "rank": 1, "summary": summary, "resource": resource}


def search_answer(*hits: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return 200, {"value": [{"searchTerms": ["budget"], "hitsContainers": [
        {"hits": list(hits), "total": len(hits), "moreResultsAvailable": False}]}]}


async def test_search_sends_one_request_for_drive_items(graph):
    graph.on("POST", "/search/query", search_answer())
    answer = await tools().files_search("budget")
    assert answer == {"results": [], "filtered_out": 0, "unreadable": 0}
    (request,) = graph.requests
    assert json.loads(request.content) == {"requests": [{
        "entityTypes": ["driveItem"], "query": {"queryString": "budget"},
        "from": 0, "size": 10}]}


async def test_search_with_sites_adds_the_path_clause(graph):
    graph.on("POST", "/search/query", search_answer())
    await tools(sites=[SITE, OTHER_SITE]).files_search("budget", limit=5)
    body = json.loads(graph.requests[0].content)
    assert body["requests"][0]["query"]["queryString"] == (
        f'(budget) (path:"{SITE}" OR path:"{OTHER_SITE}")')
    assert body["requests"][0]["size"] == 5


async def test_search_maps_hits_and_drops_those_outside_sites(graph):
    graph.on("POST", "/search/query", search_answer(
        hit("plan.docx", f"{SITE}/Shared%20Documents/plan.docx", iid="01A"),
        hit("Docs", f"{SITE}/Shared%20Documents/Docs", iid="01B", folder=True),
        hit("Home.aspx", f"{SITE}/SitePages/Home.aspx", iid="01C"),
        hit("secret.docx", "https://contoso.sharepoint.com/sites/legal/x/secret.docx", iid="01D"),
        hit("mine.docx", "https://contoso-my.sharepoint.com/personal/alice/Documents/mine.docx",
            iid="01E"),
    ))
    answer = await tools(sites=[SITE]).files_search("budget")
    assert answer["filtered_out"] == 2
    first, folder, page = answer["results"]
    assert first == {"id": f"{DRIVE}:01A", "kind": "file", "name": "plan.docx",
                     "site": SITE, "web_url": f"{SITE}/Shared%20Documents/plan.docx",
                     "modified": "2026-12-20T09:00:00Z", "modified_by": "Bob", "size": 42,
                     "summary": "the budget plan"}
    assert folder["kind"] == "folder" and page["kind"] == "page"


async def test_search_keeps_onedrive_when_no_sites_are_listed(graph):
    one = "https://contoso-my.sharepoint.com/personal/alice/Documents/mine.docx"
    graph.on("POST", "/search/query", search_answer(hit("mine.docx", one)))
    answer = await tools().files_search("budget")
    assert answer["filtered_out"] == 0
    assert answer["results"][0]["site"] == "https://contoso-my.sharepoint.com/personal/alice"


async def test_search_kind_filters_pages_and_files(graph):
    graph.on("POST", "/search/query", search_answer(
        hit("plan.docx", f"{SITE}/a/plan.docx", iid="01A"),
        hit("Home.aspx", f"{SITE}/SitePages/Home.aspx", iid="01C")))
    pages = await tools().files_search("budget", kind="pages")
    assert [r["kind"] for r in pages["results"]] == ["page"]
    files = await tools().files_search("budget", kind="files")
    assert [r["kind"] for r in files["results"]] == ["file"]


async def test_search_drops_a_hit_without_usable_ids(graph):
    graph.on("POST", "/search/query", search_answer(
        hit("x.docx", f"{SITE}/a/x.docx", drive="bad drive"),
        hit("y.docx", f"{SITE}/a/y.docx", iid="../etc")))
    answer = await tools().files_search("budget")
    assert answer == {"results": [], "filtered_out": 0, "unreadable": 2}


async def test_search_counts_a_hit_without_a_drive_as_unreadable(graph):
    lost = hit("z.docx", f"{SITE}/a/z.docx")
    del lost["resource"]["parentReference"]
    graph.on("POST", "/search/query", search_answer(lost, hit("p.docx", f"{SITE}/a/p.docx")))
    answer = await tools().files_search("budget")
    assert answer["unreadable"] == 1 and len(answer["results"]) == 1


async def test_search_with_a_root_pin_drops_other_site_collections(graph):
    root = f"https://{HOST}"
    graph.on("POST", "/search/query", search_answer(
        hit("home.docx", f"{root}/Shared%20Documents/home.docx", iid="01A"),
        hit("hr.docx", f"{root}/sites/hr/Shared%20Documents/hr.docx", iid="01B"),
        hit("t.docx", f"{root}/teams/x/Shared%20Documents/t.docx", iid="01C"),
        hit("me.docx", "https://contoso-my.sharepoint.com/personal/a/Documents/me.docx",
            iid="01D")))
    answer = await tools(sites=[root]).files_search("budget")
    assert [r["id"] for r in answer["results"]] == [f"{DRIVE}:01A"]
    assert answer["filtered_out"] == 3
    body = json.loads(graph.requests[0].content)
    assert body["requests"][0]["query"]["queryString"] == f'(budget) (path:"{root}")'


@pytest.mark.parametrize("query", ['budget"', "budget (x", "budget )", 'a "b" "c', "(a))("])
async def test_search_refuses_unbalanced_quotes_and_parentheses(graph, query):
    answer = await tools(sites=[SITE]).files_search(query)
    assert answer["error"]["code"] == "invalid_argument"
    assert answer["error"]["argument"] == "query"
    assert answer["error"]["rule"] == fc.SEARCH_TEXT_RULE
    assert query not in json.dumps(answer)
    assert graph.requests == []


async def test_search_keeps_balanced_quotes_and_parentheses(graph):
    graph.on("POST", "/search/query", search_answer())
    await tools(sites=[SITE]).files_search('"budget plan" (2026 OR 2027)')
    body = json.loads(graph.requests[0].content)
    assert body["requests"][0]["query"]["queryString"] == (
        f'("budget plan" (2026 OR 2027)) (path:"{SITE}")')


@pytest.mark.parametrize("args, argument", [
    ({"query": ""}, "query"), ({"query": "a\nb"}, "query"), ({"query": "x" * 201}, "query"),
    ({"query": "a", "kind": "images"}, "kind"), ({"query": "a", "limit": 26}, "limit"),
    ({"query": "a", "limit": True}, "limit")])
async def test_search_refuses_arguments_before_anything_is_sent(graph, args, argument):
    answer = await tools().files_search(**args)
    assert code(answer) == "invalid_argument" and answer["error"]["argument"] == argument
    assert graph.requests == []


async def test_search_maps_a_refusal(graph):
    graph.on("POST", "/search/query", 403)
    assert code(await tools().files_search("budget")) == "forbidden"


# ---------------------------------------------------------------------------
# files_list_sites
# ---------------------------------------------------------------------------
async def test_list_sites_reads_each_listed_site(graph):
    root = f"https://{HOST}"
    graph.on("GET", f"/sites/{HOST}:/sites/finance",
             (200, {"id": "s1", "displayName": "Finance", "webUrl": SITE}))
    graph.on("GET", f"/sites/{HOST}:/sites/hr", 404)
    graph.on("GET", f"/sites/{HOST}", (200, {"id": "s0", "displayName": "Home", "webUrl": root}))
    answer = await tools(sites=[SITE, OTHER_SITE, root]).files_list_sites()
    assert answer == {"sites": [{"site": SITE, "name": "Finance"},
                                {"site": root, "name": "Home"}], "unreadable": 1}
    assert all(not r.url.params.get("search") for r in graph.requests)
    assert graph.requests[0].url.params["$select"] == "id,displayName,webUrl"


async def test_list_sites_filters_listed_sites_by_query(graph):
    graph.on("GET", f"/sites/{HOST}:/sites/finance",
             (200, {"id": "s1", "displayName": "Finance", "webUrl": SITE}))
    graph.on("GET", f"/sites/{HOST}:/sites/hr",
             (200, {"id": "s2", "displayName": "People", "webUrl": OTHER_SITE}))
    answer = await tools(sites=[SITE, OTHER_SITE]).files_list_sites(query="fin")
    assert answer["sites"] == [{"site": SITE, "name": "Finance"}]


async def test_list_sites_searches_without_a_list(graph):
    graph.on("GET", "/sites", (200, {"value": [
        {"id": "s1", "displayName": "Finance", "webUrl": SITE},
        {"id": "s2", "displayName": "Bad", "webUrl": "https://evil.example.com/x"}]}))
    answer = await tools().files_list_sites(query="fin", limit=5)
    assert answer == {"sites": [{"site": SITE, "name": "Finance"}], "unreadable": 1}
    assert graph.requests[0].url.params["search"] == "fin"


# ---------------------------------------------------------------------------
# files_list_folder
# ---------------------------------------------------------------------------
def child(iid: str, name: str, *, folder: bool = False) -> dict[str, Any]:
    data = {"id": iid, "name": name, "size": 7, "webUrl": f"{SITE}/Shared%20Documents/{name}",
            "lastModifiedDateTime": "2026-12-20T09:00:00Z",
            "lastModifiedBy": {"user": {"displayName": "Bob"}},
            "parentReference": {"driveId": DRIVE}}
    data["folder" if folder else "file"] = {}
    return data


ROOT_ITEM = {"id": "01ROOT", "name": "root", "webUrl": f"{SITE}/Shared%20Documents",
             "folder": {}, "parentReference": {"driveId": DRIVE}}


async def test_list_folder_of_a_site_reads_its_library_root(graph):
    graph.on("GET", f"/sites/{HOST}:/sites/finance:/drive/root", (200, ROOT_ITEM))
    graph.on("GET", f"/drives/{DRIVE}/items/01ROOT/children", (200, {
        "value": [child("01A", "a.docx"), child("01B", "Sub", folder=True)],
        "@odata.nextLink": f"{gh.GRAPH_BASE}/drives/x/items/01ROOT/children?$skiptoken=abc"}))
    answer = await tools(sites=[SITE]).files_list_folder(site=SITE, limit=2)
    assert answer["folder"] == {"id": f"{DRIVE}:01ROOT", "name": "root",
                                "web_url": f"{SITE}/Shared%20Documents"}
    assert [(i["id"], i["kind"]) for i in answer["items"]] == [
        (f"{DRIVE}:01A", "file"), (f"{DRIVE}:01B", "folder")]
    assert answer["next_cursor"] == "c1"
    assert graph.sent("GET", f"/drives/{DRIVE}/items/01ROOT/children")[0].url.params["$top"] == "2"


async def test_list_folder_follows_a_cursor_of_this_turn(graph):
    t = tools()
    link = f"{gh.GRAPH_BASE}/drives/x/items/01ROOT/children?$skiptoken=abc"
    graph.on("GET", ITEM_PATH, (200, item(folder=True)))
    graph.on("GET", f"{ITEM_PATH}/children", (200, {"value": [], "@odata.nextLink": link}))
    graph.on("GET", "/drives/x/items/01ROOT/children", (200, {"value": [child("01Z", "z.txt")]}))
    first = await t.files_list_folder(folder_id=FILE_ID)
    second = await t.files_list_folder(folder_id=FILE_ID, cursor=first["next_cursor"])
    assert [i["id"] for i in second["items"]] == [f"{DRIVE}:01Z"]
    assert second["next_cursor"] is None
    unknown = await t.files_list_folder(folder_id=FILE_ID, cursor="c9")
    assert code(unknown) == "invalid_argument" and unknown["error"]["argument"] == "cursor"


@pytest.mark.parametrize("kwargs", [{}, {"site": SITE, "folder_id": FILE_ID}])
async def test_list_folder_takes_exactly_one_place(graph, kwargs):
    answer = await tools().files_list_folder(**kwargs)
    assert code(answer) == "invalid_argument"
    assert graph.requests == []


async def test_list_folder_refuses_a_site_outside_the_list_without_a_request(graph):
    answer = await tools(sites=[SITE]).files_list_folder(site=OTHER_SITE)
    assert code(answer) == "site_not_allowed"
    assert graph.requests == []


async def test_list_folder_of_a_file_or_a_folder_outside_sites(graph):
    graph.on("GET", ITEM_PATH, (200, item()))
    assert code(await tools().files_list_folder(folder_id=FILE_ID)) == "not_a_folder"
    graph.on("GET", ITEM_PATH, (200, item(folder=True)))
    answer = await tools(sites=[OTHER_SITE]).files_list_folder(folder_id=FILE_ID)
    assert code(answer) == "site_not_allowed"
    assert not graph.sent("GET", f"{ITEM_PATH}/children")


# ---------------------------------------------------------------------------
# files_read
# ---------------------------------------------------------------------------
async def test_read_docx_in_parts_and_the_second_part_from_the_turn_cache(graph, dl):
    long = ["A" * 25_000, FILE_TEXT, "B" * 5_000]
    serve(graph, dl, docx(long))
    t = tools()
    first = await t.files_read(RUN, FILE_ID)
    assert first["media_type"] == uploads.DOCX
    assert first["start"] == 0 and first["next_start"] == fc.READ_PART
    assert len(first["text"]) == fc.READ_PART and first["cut"] is False
    assert first["id"] == FILE_ID and first["name"] == FILE_NAME and first["web_url"] == WEB_URL
    second = await t.files_read(RUN, FILE_ID, start=first["next_start"])
    assert FILE_TEXT in second["text"] and second["next_start"] is None
    assert second["text_chars"] == first["text_chars"]
    assert len(dl.requests) == 1  # one download for both parts
    assert len(graph.sent("GET", ITEM_PATH)) == 2  # the item is read each time (its eTag)


async def test_read_xlsx_csv_and_json(graph, dl):
    serve(graph, dl, xlsx([["Item", "Cost"], ["Rail", 12]]), name="budget.xlsx")
    sheet = await tools().files_read(RUN, FILE_ID)
    assert sheet["media_type"] == uploads.XLSX
    assert "## Budget" in sheet["text"] and "Rail | 12" in sheet["text"]
    for name, data, media in (("a.csv", b"x,y\n1,2\n", uploads.CSV),
                              ("a.json", b'{"k": 1}', uploads.JSON)):
        graph.on("GET", ITEM_PATH, (200, item(name, size=len(data))))
        dl.files[DOWNLOAD] = data
        answer = await tools().files_read(RUN, FILE_ID)
        assert answer["media_type"] == media and answer["text"] == data.decode()


async def test_read_marks_cut_past_the_text_limit(graph, dl, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_TEXT_CHARS", 1_000)
    data = b"x" * 1_500
    graph.on("GET", ITEM_PATH, (200, item("long.txt", size=len(data))))
    dl.files[DOWNLOAD] = data
    answer = await tools().files_read(RUN, FILE_ID)
    assert answer["cut"] is True and answer["text_chars"] == 1_000


async def test_read_refuses_a_start_past_the_text(graph, dl):
    serve(graph, dl, b"short", name="a.txt")
    answer = await tools().files_read(RUN, FILE_ID, start=10)
    assert code(answer) == "invalid_argument" and answer["error"]["argument"] == "start"


@pytest.mark.parametrize("name, data", [
    ("photo.png", b"\x89PNG\r\n\x1a\n" + b"0" * 50),
    ("slides.pptx", b"PK\x03\x04whatever"),
    ("photo.txt", b"\x89PNG\r\n\x1a\n" + b"0" * 50),
    ("latin.txt", "caf\u00e9".encode("latin-1")),
])
async def test_read_refuses_types_it_cannot_read(graph, dl, name, data):
    graph.on("GET", ITEM_PATH, (200, item(name, size=len(data))))
    dl.files[DOWNLOAD] = data
    assert code(await tools().files_read(RUN, FILE_ID)) == "unsupported_type"


async def test_read_refuses_an_unknown_extension_without_a_download(graph, dl):
    graph.on("GET", ITEM_PATH, (200, item("slides.pptx")))
    assert code(await tools().files_read(RUN, FILE_ID)) == "unsupported_type"
    assert dl.requests == []


async def test_read_of_a_page_points_at_files_read_page(graph, dl):
    graph.on("GET", ITEM_PATH, (200, item("Home.aspx")))
    answer = await tools().files_read(RUN, FILE_ID)
    assert answer == fc.page_error()
    assert dl.requests == []


async def test_read_of_a_folder_is_not_a_file(graph, dl):
    graph.on("GET", ITEM_PATH, (200, item(folder=True)))
    assert code(await tools().files_read(RUN, FILE_ID)) == "not_a_file"


async def test_read_of_a_large_file_sends_no_download(graph, dl):
    graph.on("GET", ITEM_PATH, (200, item(size=fc.READ_MAX_BYTES + 1)))
    assert code(await tools().files_read(RUN, FILE_ID)) == "file_too_large"
    assert dl.requests == []


async def test_read_refuses_a_download_that_grows_past_the_cap(graph, dl, monkeypatch):
    monkeypatch.setattr(fc, "READ_MAX_BYTES", 100)
    graph.on("GET", ITEM_PATH, (200, item("a.txt", size=None)))
    dl.files[DOWNLOAD] = b"x" * 101
    assert code(await tools().files_read(RUN, FILE_ID)) == "file_too_large"


async def test_read_outside_sites_sends_no_download(graph, dl):
    graph.on("GET", ITEM_PATH, (200, item()))
    assert code(await tools(sites=[OTHER_SITE]).files_read(RUN, FILE_ID)) == "site_not_allowed"
    assert dl.requests == []


@pytest.mark.parametrize("download", [
    DOWNLOAD.replace(HOST, "evil.example.com"),
    DOWNLOAD.replace("https://", "http://"),
    DOWNLOAD.replace(HOST, HOST + ":8443"),
    DOWNLOAD.replace(HOST, HOST + ":443"),
    DOWNLOAD.replace(HOST, "user@" + HOST),
    DOWNLOAD.replace(HOST, "fabrikam.sharepoint.com"),
    DOWNLOAD.replace(HOST, "CONTOSO.sharepoint.com"),
    DOWNLOAD + "#x",
    DOWNLOAD.replace("download.aspx", "down load.aspx"),
    None,
])
async def test_read_refuses_a_download_location_off_the_item_host(graph, dl, download):
    graph.on("GET", ITEM_PATH, (200, item(download=download)))
    dl.files[DOWNLOAD] = b"x"
    assert code(await tools().files_read(RUN, FILE_ID)) == "provider_error"
    assert dl.requests == []


async def test_download_sends_no_authorization_and_follows_no_redirect(graph, dl):
    serve(graph, dl, b"plain text", name="a.txt")
    await tools().files_read(RUN, FILE_ID)
    (request,) = dl.requests
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers
    elsewhere = f"https://{HOST}/elsewhere"
    dl.files[DOWNLOAD] = httpx.Response(302, headers={"location": elsewhere}, stream=_Raising())
    dl.requests.clear()
    assert code(await tools().files_read(RUN, FILE_ID)) == "provider_error"
    assert [str(r.url) for r in dl.requests] == [DOWNLOAD]


async def test_a_lost_download_is_unreachable(graph, dl, monkeypatch):
    def boom(_request):
        raise httpx.ConnectError("no route")

    serve(graph, dl, b"x", name="a.txt")
    monkeypatch.setattr(gfd, "DOWNLOAD_TRANSPORT", httpx.MockTransport(boom))
    assert code(await tools().files_read(RUN, FILE_ID)) == "unreachable"


async def test_a_zip_bomb_is_refused_by_the_guarded_reader(graph, dl):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"\0" * (uploads.MAX_UNCOMPRESSED_BYTES + 1))
    data = buf.getvalue()
    assert len(data) < fc.READ_MAX_BYTES
    serve(graph, dl, data)
    assert code(await tools().files_read(RUN, FILE_ID)) == "file_too_large"


async def test_read_refuses_a_bad_id_and_maps_graph_refusals(graph, dl):
    answer = await tools().files_read(RUN, "no-colon")
    assert code(answer) == "invalid_argument" and answer["error"]["argument"] == "file_id"
    assert graph.requests == []
    graph.on("GET", ITEM_PATH, 404)
    assert code(await tools().files_read(RUN, FILE_ID)) == "not_found"
    graph.on("GET", ITEM_PATH, 403)
    assert code(await tools().files_read(RUN, FILE_ID)) == "forbidden"


async def test_the_item_read_selects_the_download_location(graph, dl):
    serve(graph, dl, b"x", name="a.txt")
    await tools().files_read(RUN, FILE_ID)
    (request,) = graph.sent("GET", ITEM_PATH)
    assert request.url.params["$select"] == (
        "id,name,size,file,folder,webUrl,eTag,@microsoft.graph.downloadUrl")


# ---------------------------------------------------------------------------
# PDF: the seam of Task 7 (graph_files_pdf)
# ---------------------------------------------------------------------------
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


async def test_a_pdf_without_the_pdf_module_is_unsupported(graph, dl, monkeypatch):
    monkeypatch.setitem(sys.modules, "agents.connectors.graph_files_pdf", None)
    serve(graph, dl, PDF, name="report.pdf")
    assert code(await tools().files_read(RUN, FILE_ID)) == "unsupported_type"


async def test_a_pdf_goes_to_the_pdf_module(graph, dl, monkeypatch):
    calls: list[Any] = []
    fake = ModuleType("agents.connectors.graph_files_pdf")

    async def pdf_return(tools_, run_ctx, found, data):
        calls.append((tools_, run_ctx, found, data))
        return {"from": "pdf"}

    fake.pdf_return = pdf_return  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agents.connectors.graph_files_pdf", fake)
    serve(graph, dl, PDF, name="report.pdf")
    t = tools()
    assert await t.files_read(RUN, FILE_ID) == {"from": "pdf"}
    (_t, run_ctx, found, data), = calls
    assert _t is t and run_ctx is RUN and data == PDF
    assert found == {"id": FILE_ID, "drive": DRIVE, "item": ITEM, "name": "report.pdf",
                     "size": len(PDF), "web_url": WEB_URL, "start": 0}


async def test_the_pdf_module_may_refuse_before_the_download(graph, dl, monkeypatch):
    fake = ModuleType("agents.connectors.graph_files_pdf")

    def before_download(_tools, _run_ctx, _found):
        return fc.budget_error()

    async def pdf_return(*_a):  # pragma: no cover - never reached
        raise AssertionError

    fake.before_download = before_download  # type: ignore[attr-defined]
    fake.pdf_return = pdf_return  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agents.connectors.graph_files_pdf", fake)
    serve(graph, dl, PDF, name="report.pdf")
    assert code(await tools().files_read(RUN, FILE_ID)) == "document_budget"
    assert dl.requests == []


# ---------------------------------------------------------------------------
# Nothing of a file, a site or the download URL in the log
# ---------------------------------------------------------------------------
async def test_the_log_holds_no_url_name_or_text(graph, dl, caplog):
    caplog.set_level(logging.DEBUG)
    serve(graph, dl, docx([FILE_TEXT]))
    await tools().files_read(RUN, FILE_ID)
    graph.on("GET", ITEM_PATH, (200, item(download=DOWNLOAD.replace(HOST, "evil.example.com"))))
    await tools().files_read(RUN, FILE_ID)
    dl.files[DOWNLOAD] = httpx.Response(500, stream=_Raising())
    graph.on("GET", ITEM_PATH, (200, item()))
    await tools().files_read(RUN, FILE_ID)
    graph.on("POST", "/search/query", search_answer(hit(FILE_NAME, WEB_URL)))
    await tools(sites=[SITE]).files_search("budget")
    text = caplog.text
    for secret in (TOKEN, "download.aspx", FILE_NAME, FILE_TEXT, "finance", HOST):
        assert secret not in text
