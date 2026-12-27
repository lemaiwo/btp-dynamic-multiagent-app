"""``files_read_page`` of the connector type ``sharepoint``
(``agents/connectors/graph_files_page.py``): a SharePoint site page's text over
Microsoft Graph v1.0, on an ``httpx.MockTransport`` standing in for Graph.

The page fixtures follow the example response of the Microsoft Learn page
"Get sitePage" (``$expand=canvasLayout``) with synthetic values.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_graph_files_page.py -q
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import files_contract as fc  # noqa: E402
from agents.connectors import graph_files as gf  # noqa: E402
from agents.connectors import graph_files_page as gp  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.webchat import uploads  # noqa: E402

HOST = "contoso.sharepoint.com"
SITE = f"https://{HOST}/sites/finance"
OTHER_SITE = f"https://{HOST}/sites/hr"
DRIVE = "b!drive-AbC_1"
ITEM = "01PAGEITEM"
FILE_ID = f"{DRIVE}:{ITEM}"
SITE_ID = "00000000-0000-0000-0000-000000000001"
PAGE_ID = "00000000-0000-0000-0000-0000000000aa"
PAGE_NAME = "page-marker-name-5521.aspx"
PAGE_TITLE = "page-marker-title-7310"
PAGE_TEXT = "page-marker-text-8842"
WEB_URL = f"{SITE}/SitePages/{PAGE_NAME}"
ITEM_PATH = f"/drives/{DRIVE}/items/{ITEM}"
PAGE_PATH = f"/sites/{SITE_ID}/pages/{PAGE_ID}/microsoft.graph.sitePage"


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
    """Routes by method and the path below /v1.0; records every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Any]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, *answers: Any) -> None:
        self.routes[(method, path)] = list(answers)

    def sent(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests
                if r.url.raw_path.decode().split("?")[0] == "/v1.0" + path]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0].removeprefix("/v1.0")
        answers = self.routes.get((request.method, path))
        if not answers:
            return httpx.Response(404, stream=_Raising())
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, int):
            return httpx.Response(answer, stream=_Raising())
        return httpx.Response(200, json=answer)


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(gh, "sleep", no_sleep)
    return fake


def ctx(**config: Any) -> SimpleNamespace:
    closers: list[Any] = []
    return SimpleNamespace(config={"tenant": "example.com", "client_id": "0" * 8, **config},
                           sign_in_key="connector:microsoft:k", owner="alice",
                           closers=closers, on_close=closers.append)


def reader(**config: Any) -> gp.PageReader:
    return gp.PageReader(gf.FilesTools(gh.GraphClient(Bearer()), ctx(**config)))


def code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


def item(name: str = PAGE_NAME, *, web_url: str = WEB_URL, folder: bool = False,
         ids: dict[str, Any] | None = None, etag: str = '"{AA},3"') -> dict[str, Any]:
    data: dict[str, Any] = {"id": ITEM, "name": name, "webUrl": web_url, "eTag": etag,
                            "sharepointIds": ids if ids is not None else {
                                "siteId": SITE_ID, "listItemUniqueId": PAGE_ID,
                                "siteUrl": SITE, "listItemId": "7"}}
    if folder:
        data["folder"] = {"childCount": 0}
    return data


def text_part(html: str, odata: str = "#microsoft.graph.textWebPart") -> dict[str, Any]:
    return {"@odata.type": odata, "id": "00000000-0000-0000-0000-0000000000f1",
            "innerHtml": html}


def image_part() -> dict[str, Any]:
    return {"@odata.type": "#microsoft.graph.standardWebPart",
            "id": "00000000-0000-0000-0000-0000000000f2",
            "webPartType": "00000000-0000-0000-0000-0000000000f3",
            "data": {"title": "image-marker-6610", "properties": {"imageSourceType": 2}}}


def page(*sections: list[list[dict[str, Any]]], vertical: list[dict[str, Any]] | None = None,
         title: str = PAGE_TITLE, web_url: str = WEB_URL) -> dict[str, Any]:
    layout: dict[str, Any] = {"horizontalSections": [
        {"id": str(n), "layout": "oneColumn", "emphasis": "none",
         "columns": [{"id": str(m), "width": 12, "webparts": parts}
                     for m, parts in enumerate(columns, 1)]}
        for n, columns in enumerate(sections, 1)]}
    if vertical is not None:
        layout["verticalSection"] = {"emphasis": "none", "webparts": vertical}
    return {"id": PAGE_ID, "name": PAGE_NAME, "title": title, "webUrl": web_url,
            "pageLayout": "article", "canvasLayout": layout}


def serve(graph: FakeGraph, node: Any = None, answer: Any = None) -> None:
    graph.on("GET", ITEM_PATH, node if node is not None else item())
    graph.on("GET", PAGE_PATH, answer if answer is not None else page(
        [[text_part(f"<h1>Heading</h1><p>{PAGE_TEXT}</p>")]]))


# ---------------------------------------------------------------------------
# The two Graph calls
# ---------------------------------------------------------------------------
async def test_reads_the_item_then_the_site_page(graph) -> None:
    serve(graph)
    answer = await reader().files_read_page(FILE_ID)
    first, second = graph.requests
    assert first.method == "GET" and second.method == "GET"
    assert first.url.raw_path.decode().split("?")[0] == "/v1.0" + ITEM_PATH
    assert dict(first.url.params) == {"$select": "id,name,webUrl,eTag,sharepointIds"}
    assert second.url.raw_path.decode().split("?")[0] == "/v1.0" + PAGE_PATH
    assert dict(second.url.params) == {"$select": "id,title,webUrl",
                                       "$expand": "canvasLayout"}
    assert answer == {"id": FILE_ID, "title": PAGE_TITLE, "web_url": WEB_URL,
                      "text": f"{PAGE_TITLE}\n\nHeading\n\n{PAGE_TEXT}",
                      "text_chars": len(f"{PAGE_TITLE}\n\nHeading\n\n{PAGE_TEXT}"),
                      "start": 0, "next_start": None, "cut": False, "skipped": 0}


async def test_text_parts_in_layout_order(graph) -> None:
    serve(graph, answer=page(
        [[text_part("<p>one</p>")], [text_part("<p>two</p>", "#oneDrive.textWebPart")]],
        [[image_part(), text_part("<p>three</p>")]],
        vertical=[text_part("<p>four</p>")]))
    answer = await reader().files_read_page(FILE_ID)
    assert answer["text"] == f"{PAGE_TITLE}\n\none\n\ntwo\n\nthree\n\nfour"
    assert answer["skipped"] == 1


async def test_a_page_of_images_only_has_no_text(graph) -> None:
    serve(graph, answer=page([[image_part(), image_part()]]))
    answer = await reader().files_read_page(FILE_ID)
    assert answer["text"] == PAGE_TITLE
    assert answer["skipped"] == 2
    assert "image-marker-6610" not in str(answer)


async def test_a_script_is_no_text(graph) -> None:
    serve(graph, answer=page([[text_part(
        "<p>visible</p><script>alert('script-marker-1')</script><style>p{}</style>")]]))
    answer = await reader().files_read_page(FILE_ID)
    assert "visible" in answer["text"]
    assert "script-marker-1" not in answer["text"] and "p{}" not in answer["text"]


async def test_control_characters_are_dropped(graph) -> None:
    serve(graph, answer=page([[text_part("<p>a\u202eb\x07c</p>")]]))
    answer = await reader().files_read_page(FILE_ID)
    assert answer["text"].endswith("abc")


async def test_the_name_stands_in_for_a_missing_title(graph) -> None:
    answer_page = page([[text_part("<p>x</p>")]])
    del answer_page["title"]
    serve(graph, answer=answer_page)
    answer = await reader().files_read_page(FILE_ID)
    assert answer["title"] == "page-marker-name-5521"


# ---------------------------------------------------------------------------
# Refusals before the page read
# ---------------------------------------------------------------------------
async def test_a_file_that_is_no_page_is_unsupported(graph) -> None:
    serve(graph, node=item("report.docx"))
    assert code(await reader().files_read_page(FILE_ID)) == "unsupported_type"
    assert graph.sent(PAGE_PATH) == []


async def test_a_folder_is_not_a_file(graph) -> None:
    serve(graph, node=item(folder=True))
    assert code(await reader().files_read_page(FILE_ID)) == "not_a_file"


async def test_a_page_outside_the_sites_is_refused_unread(graph) -> None:
    serve(graph)
    assert code(await reader(sites=[OTHER_SITE]).files_read_page(FILE_ID)) == "site_not_allowed"
    assert graph.sent(PAGE_PATH) == []


async def test_a_page_within_the_sites_is_read(graph) -> None:
    serve(graph)
    answer = await reader(sites=[SITE]).files_read_page(FILE_ID)
    assert answer["text_chars"] > 0


async def test_the_page_answer_url_must_pass_the_site_rule_too(graph) -> None:
    serve(graph, answer=page([[text_part(f"<p>{PAGE_TEXT}</p>")]],
                             web_url=f"{OTHER_SITE}/SitePages/x.aspx"))
    answer = await reader(sites=[SITE]).files_read_page(FILE_ID)
    assert code(answer) == "site_not_allowed"
    assert PAGE_TEXT not in str(answer)


@pytest.mark.parametrize("ids", [
    {}, {"siteId": SITE_ID}, {"listItemUniqueId": PAGE_ID},
    {"siteId": "not-a-guid", "listItemUniqueId": PAGE_ID},
    {"siteId": SITE_ID, "listItemUniqueId": "../x"},
    {"siteId": SITE_ID, "listItemUniqueId": 5},
])
async def test_ids_that_are_no_guids_are_unsupported(graph, ids) -> None:
    serve(graph, node=item(ids=ids))
    assert code(await reader().files_read_page(FILE_ID)) == "unsupported_type"
    assert graph.sent(PAGE_PATH) == []


async def test_an_item_without_sharepoint_ids_is_unsupported(graph) -> None:
    node = item()
    del node["sharepointIds"]
    serve(graph, node=node)
    assert code(await reader().files_read_page(FILE_ID)) == "unsupported_type"


@pytest.mark.parametrize("bad", ["no-colon", 5, None, "a:b:c/../d"])
async def test_a_bad_file_id_is_refused_without_a_request(graph, bad) -> None:
    answer = await reader().files_read_page(bad)
    assert answer["error"] == {"code": "invalid_argument",
                               "message": fc.ERROR_MESSAGES["invalid_argument"],
                               "argument": "file_id", "rule": fc.FILE_ID_RULE}
    assert graph.requests == []


@pytest.mark.parametrize("start", [-1, True, "0", 1.5])
async def test_a_bad_start_is_refused(graph, start) -> None:
    answer = await reader().files_read_page(FILE_ID, start=start)
    assert answer["error"]["argument"] == "start"
    assert graph.requests == []


# ---------------------------------------------------------------------------
# Graph's refusals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status, expected", [(403, "forbidden"), (404, "not_found"),
                                              (429, "throttled"), (500, "provider_error")])
async def test_item_read_refusals(graph, status, expected) -> None:
    graph.on("GET", ITEM_PATH, status)
    assert code(await reader().files_read_page(FILE_ID)) == expected


@pytest.mark.parametrize("status, expected", [(403, "forbidden"), (404, "not_found"),
                                              (429, "throttled")])
async def test_page_read_refusals(graph, status, expected) -> None:
    serve(graph, answer=status)
    assert code(await reader().files_read_page(FILE_ID)) == expected


@pytest.mark.parametrize("layout", [None, "x", {"horizontalSections": "x"},
                                    {"horizontalSections": [{"columns": "x"}]},
                                    {"horizontalSections": [{"columns": [{"webparts": 1}]}]},
                                    {"verticalSection": "x"}])
async def test_a_layout_that_cannot_be_read_is_unsupported(graph, layout) -> None:
    answer_page = page()
    if layout is None:
        del answer_page["canvasLayout"]
    else:
        answer_page["canvasLayout"] = layout
    serve(graph, answer=answer_page)
    assert code(await reader().files_read_page(FILE_ID)) == "unsupported_type"


# ---------------------------------------------------------------------------
# Parts, cut and the per-turn cache
# ---------------------------------------------------------------------------
async def test_parts_of_20000_and_cut(graph, monkeypatch) -> None:
    monkeypatch.setattr(uploads, "MAX_TEXT_CHARS", 50_000)
    body = "x" * 60_000
    serve(graph, answer=page([[text_part(f"<p>{body}</p>")]]))
    r = reader()
    first = await r.files_read_page(FILE_ID)
    assert first["text_chars"] == 50_000 and first["cut"] is True
    assert len(first["text"]) == fc.READ_PART and first["next_start"] == fc.READ_PART
    second = await r.files_read_page(FILE_ID, start=first["next_start"])
    assert second["start"] == fc.READ_PART and second["next_start"] == 2 * fc.READ_PART
    third = await r.files_read_page(FILE_ID, start=second["next_start"])
    assert len(third["text"]) == 10_000 and third["next_start"] is None
    # The page itself was read once: the turn kept its text.
    assert len(graph.sent(PAGE_PATH)) == 1
    assert len(graph.sent(ITEM_PATH)) == 3


async def test_a_start_past_the_text_is_refused(graph) -> None:
    serve(graph)
    answer = await reader().files_read_page(FILE_ID, start=10_000)
    assert answer["error"]["argument"] == "start"
    assert answer["error"]["rule"] == "must be below text_chars"


async def test_the_cache_keeps_three_pages(graph) -> None:
    r = reader()
    for n in range(4):
        serve(graph, node=item(etag=f'"{{AA}},{n}"'))
        await r.files_read_page(FILE_ID)
    assert len(graph.sent(PAGE_PATH)) == 4
    serve(graph, node=item(etag='"{AA},0"'))
    await r.files_read_page(FILE_ID)
    assert len(graph.sent(PAGE_PATH)) == 5  # the oldest was dropped
    serve(graph, node=item(etag='"{AA},3"'))
    await r.files_read_page(FILE_ID)
    assert len(graph.sent(PAGE_PATH)) == 5  # still kept


async def test_a_new_version_is_read_again(graph) -> None:
    r = reader()
    serve(graph, node=item(etag='"{AA},1"'))
    await r.files_read_page(FILE_ID)
    serve(graph, node=item(etag='"{AA},2"'))
    await r.files_read_page(FILE_ID)
    assert len(graph.sent(PAGE_PATH)) == 2


async def test_a_cache_hit_after_the_item_moved_outside_the_sites_is_refused(graph) -> None:
    r = reader(sites=[SITE])
    serve(graph)
    assert "text" in await r.files_read_page(FILE_ID)
    # The same version, now under another site: the site rule runs before
    # the turn's cache is asked.
    graph.on("GET", ITEM_PATH, item(web_url=f"{OTHER_SITE}/SitePages/{PAGE_NAME}"))
    assert code(await r.files_read_page(FILE_ID)) == "site_not_allowed"
    assert len(graph.sent(PAGE_PATH)) == 1


async def test_a_refused_sign_in_propagates(graph) -> None:
    # A 401 is the turn's sign_in_required (its guard), never a tool refusal.
    from agents.oauth2 import OAuthAuthorizationRequired

    graph.on("GET", ITEM_PATH, 401)
    with pytest.raises(OAuthAuthorizationRequired):
        await reader().files_read_page(FILE_ID)


async def test_an_answer_over_the_result_cap_is_refused(graph, monkeypatch) -> None:
    serve(graph)
    monkeypatch.setattr(gf, "MAX_RESULT_CHARS", 50)
    assert code(await reader().files_read_page(FILE_ID)) == "result_too_large"


def test_the_cap_is_graph_files_public_one() -> None:
    import inspect

    assert "too_large" in gf.__all__ and not hasattr(gf, "_too_large")
    assert "gf.too_large(" in inspect.getsource(gp)


async def test_at_most_two_hundred_web_parts_are_read(graph) -> None:
    parts = [text_part(f"<p>part-{n:03d}</p>") for n in range(gp.MAX_WEB_PARTS + 30)]
    serve(graph, answer=page([parts], vertical=[image_part()]))
    answer = await reader().files_read_page(FILE_ID)
    assert "part-199" in answer["text"] and "part-200" not in answer["text"]
    assert answer["skipped"] == 31


# ---------------------------------------------------------------------------
# The toolset, the stored history and the log
# ---------------------------------------------------------------------------
def test_the_toolset_registers_files_read_page() -> None:
    toolset = gf.toolset_for(gh.GraphClient(Bearer()), ctx())
    assert fc.READ_PAGE in toolset.tools
    description = toolset.tools[fc.READ_PAGE].description
    assert description.endswith(fc.DATA_NOTE)


async def test_the_stored_history_keeps_the_line_and_the_id(graph) -> None:
    serve(graph)
    answer = await reader().files_read_page(FILE_ID)
    activity = next(a for a in fc.ACTIVITY if a.tool == fc.READ_PAGE)
    assert activity.keep_return is False
    assert ca.summary_line(activity, answer) == (
        f"files_read_page: 1 page, {answer['text_chars']} chars")
    assert ca.ids_of(activity, answer) == [FILE_ID]
    assert ca.summary_line(activity, fc.error("not_found")) == "error: not_found"


async def test_the_log_holds_no_title_name_or_text(graph, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    serve(graph)
    await reader().files_read_page(FILE_ID)
    serve(graph, answer=403)
    await reader().files_read_page(FILE_ID)
    serve(graph, answer=page([[text_part("<p>" + PAGE_TEXT)]]))
    await reader().files_read_page(FILE_ID)
    text = caplog.text
    for marker in (PAGE_TITLE, PAGE_TEXT, PAGE_NAME, "page-marker", SITE_ID, PAGE_ID):
        assert marker not in text
