"""The Graph client's raw-bytes write (``GraphClient.put_content``) and its
paging read (``GraphClient.next_page``), and the shared HTML-to-text helper
(``agents/connectors/html_text.py``), on an ``httpx.MockTransport`` that
stands in for Microsoft Graph.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_graph_http_more.py -q
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.connectors import gmail_mail as gm  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.connectors import html_text as ht  # noqa: E402
from agents.oauth2 import OAuthAuthorizationRequired  # noqa: E402

TOKEN = "token-secret-7731"
FILE_NAME = "marker-file-4410.docx"
PATH = f"/drives/b!abc/items/01FOLDER:/{FILE_NAME}:/content"
QUERY = "@microsoft.graph.conflictBehavior=fail"
DATA = b"PK\x03\x04 marker-bytes-9921"
MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
NEXT = "https://graph.microsoft.com/v1.0/me/chats?$top=50&$skiptoken=marker-skip-6612"


class _Raising(httpx.AsyncByteStream):
    """An error body that fails when anybody reads it."""

    async def __aiter__(self):
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover


class _Bearer(httpx.Auth):
    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {TOKEN}"
        yield request


class FakeGraph:
    """Answers every request with the next of ``answers`` (the last one
    repeats); records every request."""

    def __init__(self) -> None:
        self.answers: list[Any] = []
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, int):
            if 200 <= answer < 300:
                return httpx.Response(answer)
            return httpx.Response(answer, stream=_Raising())
        status, body = answer
        return httpx.Response(status, json=body)


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(gh, "sleep", no_sleep)
    return fake


@pytest.fixture
async def client(graph: FakeGraph):
    made = gh.GraphClient(_Bearer(), sign_in_key="connector:microsoft:test")
    yield made
    await made.aclose()


def _no_secrets_in(caplog: pytest.LogCaptureFixture) -> None:
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in ("graph.microsoft.com", TOKEN, FILE_NAME, "conflictBehavior",
                   "marker-skip-6612", "marker-bytes-9921", "skiptoken"):
        assert secret not in text, secret


# ---------------------------------------------------------------------------
# put_content
# ---------------------------------------------------------------------------
async def test_put_content_sends_the_bytes_once_with_the_literal_query(
        graph: FakeGraph, client: gh.GraphClient, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    graph.answers = [(201, {"id": "01NEW", "name": FILE_NAME, "size": len(DATA)})]
    answer = await client.put_content(PATH, DATA, MEDIA, query=QUERY)
    assert answer == {"id": "01NEW", "name": FILE_NAME, "size": len(DATA)}
    assert len(graph.requests) == 1
    request = graph.requests[0]
    assert request.method == "PUT"
    assert request.content == DATA
    assert request.headers["content-type"] == MEDIA
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.url.host == "graph.microsoft.com"
    assert request.url.query == QUERY.encode()
    assert request.url.raw_path.endswith(b"/content?" + QUERY.encode())
    assert b"%40" not in request.url.raw_path
    _no_secrets_in(caplog)


async def test_put_content_answers_none_for_an_empty_expected_answer(
        graph: FakeGraph, client: gh.GraphClient) -> None:
    graph.answers = [201]
    assert await client.put_content(PATH, DATA, MEDIA, query=QUERY) is None


async def test_put_content_409_is_refused_not_sent_and_its_body_unread(
        graph: FakeGraph, client: gh.GraphClient, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    graph.answers = [409]
    with pytest.raises(gh.GraphError) as info:
        await client.put_content(PATH, DATA, MEDIA, query=QUERY)
    assert info.value.status == 409
    assert info.value.sent is False
    assert info.value.code == "provider_error"
    assert len(graph.requests) == 1
    _no_secrets_in(caplog)


@pytest.mark.parametrize("answer", [
    500, 503,
    httpx.Response(302, headers={"location": "https://example.com/elsewhere"}),
    200,
    httpx.ReadTimeout("read timed out"),
    httpx.RemoteProtocolError("connection lost"),
    httpx.WriteError("write failed"),
])
async def test_put_content_that_may_have_landed_is_outcome_unknown_and_never_repeated(
        graph: FakeGraph, client: gh.GraphClient, caplog, answer: Any) -> None:
    caplog.set_level(logging.DEBUG)
    graph.answers = [answer]
    with pytest.raises(gh.GraphError) as info:
        await client.put_content(PATH, DATA, MEDIA, query=QUERY)
    assert info.value.code == "outcome_unknown"
    assert info.value.sent is True
    assert len(graph.requests) == 1
    _no_secrets_in(caplog)


async def test_put_content_past_our_deadline_is_outcome_unknown(
        graph: FakeGraph, client: gh.GraphClient) -> None:
    import asyncio

    async def slow(request: httpx.Request) -> httpx.Response:
        graph.requests.append(request)
        await asyncio.sleep(5)
        return httpx.Response(201)

    client._http._transport = httpx.MockTransport(slow)
    with pytest.raises(gh.GraphError) as info:
        await client.put_content(PATH, DATA, MEDIA, query=QUERY, deadline=0.05)
    assert info.value.code == "outcome_unknown"
    assert info.value.sent is True
    assert len(graph.requests) == 1


@pytest.mark.parametrize("error", [
    httpx.ConnectError("no route"), httpx.ConnectTimeout("connect timed out"),
])
async def test_put_content_never_connected_is_unreachable(
        graph: FakeGraph, client: gh.GraphClient, caplog, error: Exception) -> None:
    caplog.set_level(logging.DEBUG)
    graph.answers = [error]
    with pytest.raises(gh.GraphError) as info:
        await client.put_content(PATH, DATA, MEDIA, query=QUERY)
    assert info.value.code == "unreachable"
    assert info.value.sent is False
    _no_secrets_in(caplog)


async def test_put_content_401_asks_for_a_sign_in(
        graph: FakeGraph, client: gh.GraphClient) -> None:
    graph.answers = [401]
    with pytest.raises(OAuthAuthorizationRequired):
        await client.put_content(PATH, DATA, MEDIA, query=QUERY)
    assert len(graph.requests) == 1


@pytest.mark.parametrize("path, query", [
    ("drives/x/content", QUERY),                 # not absolute
    ("/drives/x/content?a=b", QUERY),            # a query in the path
    ("/drives/x/content#frag", QUERY),
    ("https://example.com/v1.0/x", QUERY),       # another host
    ("//example.com/x", QUERY),
    ("/drives/x/content", "a=b c"),              # whitespace
    ("/drives/x/content", "a=b#c"),
    ("/drives/x/content", "a=b\nc"),
    ("/drives/x/content", ""),
    ("/drives/x/items/a%:/b:/content", QUERY),  # a % that is no percent-escape
    ("/drives/x/items/a%zz:/b:/content", QUERY),
    ("/drives/x/items/a%2:/b:/content", QUERY),
    ("/drives/x/items/a:/%2E%2E:/content", QUERY),  # an encoded dot segment
])
async def test_put_content_refuses_a_path_or_query_of_another_form(
        graph: FakeGraph, client: gh.GraphClient, path: str, query: str) -> None:
    graph.answers = [201]
    with pytest.raises(ValueError):
        await client.put_content(path, DATA, MEDIA, query=query)
    assert graph.requests == []


async def test_put_content_takes_a_percent_escape(
        graph: FakeGraph, client: gh.GraphClient) -> None:
    graph.answers = [(201, {"id": "01NEW"})]
    await client.put_content("/drives/x/items/a:/b%20c%2Bd.docx:/content", DATA, MEDIA,
                             query=QUERY)
    assert len(graph.requests) == 1


async def test_put_content_refuses_bytes_over_its_own_cap(
        graph: FakeGraph, client: gh.GraphClient, monkeypatch) -> None:
    # The caller bounds an upload lower (sharepoint: 10 MB); this is the last
    # guard, Graph's simple-upload size.
    assert gh.PUT_MAX_BYTES == 250 * 1024 * 1024
    monkeypatch.setattr(gh, "PUT_MAX_BYTES", len(DATA) - 1)
    graph.answers = [201]
    with pytest.raises(ValueError):
        await client.put_content(PATH, DATA, MEDIA, query=QUERY)
    assert graph.requests == []


async def test_put_content_refuses_data_that_is_not_bytes(
        graph: FakeGraph, client: gh.GraphClient) -> None:
    graph.answers = [201]
    with pytest.raises(TypeError):
        await client.put_content(PATH, "text", MEDIA, query=QUERY)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await client.put_content(PATH, DATA, "text/plain\r\nX-Evil: 1", query=QUERY)
    assert graph.requests == []


# ---------------------------------------------------------------------------
# next_page
# ---------------------------------------------------------------------------
async def test_next_page_reads_a_graph_link_as_given(
        graph: FakeGraph, client: gh.GraphClient, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    graph.answers = [(200, {"value": [{"id": "1"}]})]
    answer = await client.next_page(NEXT)
    assert answer == {"value": [{"id": "1"}]}
    assert len(graph.requests) == 1
    request = graph.requests[0]
    assert request.method == "GET"
    assert str(request.url) == NEXT
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    _no_secrets_in(caplog)


async def test_next_page_repeats_a_429_like_a_read(
        graph: FakeGraph, client: gh.GraphClient) -> None:
    graph.answers = [httpx.Response(429, headers={"retry-after": "1"}, stream=_Raising()),
                     (200, {"value": []})]
    assert await client.next_page(NEXT) == {"value": []}
    assert len(graph.requests) == 2


async def test_next_page_refused_by_graph_is_its_status_code(
        graph: FakeGraph, client: gh.GraphClient) -> None:
    graph.answers = [403]
    with pytest.raises(gh.GraphError) as info:
        await client.next_page(NEXT)
    assert info.value.code == "forbidden"


@pytest.mark.parametrize("link", [
    "https://example.com/v1.0/me/chats?$skiptoken=x",
    "http://graph.microsoft.com/v1.0/me/chats?$skiptoken=x",
    "https://graph.microsoft.com/beta/me/chats?$skiptoken=x",
    "https://graph.microsoft.com/v1.0",
    "https://graph.microsoft.com/v1.0?x=1",
    "https://graph.microsoft.com.example.com/v1.0/me",
    "https://graph.microsoft.com:443/v1.0/me/chats",
    "https://graph.microsoft.com:8443/v1.0/me/chats",
    "https://user@graph.microsoft.com/v1.0/me/chats",
    "https://graph.microsoft.com/v1.0/../beta/me",
    "https://graph.microsoft.com/v1.0/me/../../beta/me",
    "https://graph.microsoft.com/v1.0/%2e%2e/beta/me",
    "https://graph.microsoft.com/v1.0/%2E%2E/beta/me",
    "https://graph.microsoft.com/v1.0/me\\..\\..\\beta",
    "https://graph.microsoft.com/v1.0/me/chats#x",
    "https://graph.microsoft.com/v1.0/me/chats?x=1 2",
    "https://graph.microsoft.com/v1.0/me/chats\n",
    "/v1.0/me/chats",
    "/me/chats",
    "",
    None,
    42,
    "https://graph.microsoft.com/v1.0/" + "a" * 5000,
])
async def test_next_page_refuses_a_link_outside_graph_v1(
        graph: FakeGraph, client: gh.GraphClient, caplog, link: Any) -> None:
    caplog.set_level(logging.DEBUG)
    graph.answers = [(200, {"value": []})]
    with pytest.raises(gh.GraphError) as info:
        await client.next_page(link)
    assert info.value.code == "provider_error"
    assert info.value.sent is False
    assert graph.requests == []
    if isinstance(link, str) and link:
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert link not in text


# ---------------------------------------------------------------------------
# html_text (moved from gmail_mail, behaviour unchanged)
# ---------------------------------------------------------------------------
def test_html_text_turns_markup_into_text() -> None:
    markup = ("<html><head><title>T</title><style>p{}</style></head><body>"
              "<p>Hello&nbsp;<b>Bob</b>,</p><script>alert(1)</script>"
              "<div>line   two</div><br><br><br><br><ul><li>a</li><li>b</li></ul>"
              "&lt;tag&gt; &amp;</body></html>")
    assert ht.html_text(markup) == "Hello\xa0Bob,\n\nline two\n\na\n\nb\n<tag> &"


def test_html_text_cuts_at_the_limit_with_the_fixed_note() -> None:
    text = ht.html_text("<p>" + "word " * 50 + "</p>", 40)
    assert text.endswith("\n\n" + ht.HTML_CUT_NOTE)
    assert text.count("word") < 10
    assert ht.html_text("<p>short</p>", 40) == "short"


def test_html_text_reads_malformed_markup_as_far_as_it_goes() -> None:
    assert ht.html_text("<p>open <b>never closed") == "open never closed"
    assert ht.html_text("") == ""


def test_gmail_keeps_its_name_and_its_cap() -> None:
    assert gm.HTML_MAX_CHARS == ht.HTML_MAX_CHARS == 1_000_000
    assert gm.HTML_CUT_NOTE == ht.HTML_CUT_NOTE
    assert gm.html_text("<p>a</p><p>b</p>") == ht.html_text("<p>a</p><p>b</p>") == "a\n\nb"
