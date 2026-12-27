"""A SharePoint PDF handed to the model (``agents/connectors/graph_files_pdf.py``):
``files_read`` of a PDF answers a ``ToolReturn`` whose content is the PDF as
``BinaryContent``, bounded by the page cap and the per-run document budget;
and, through a real web chat turn, the model gets the PDF while the stored
history keeps only the placeholder, the fixed line and the id.

The Graph and download doubles are those of
``tests/test_connectors_graph_files.py``; the turn harness is
``tests/connectors_turn_helpers.py``. Every PDF is made in the test.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_graph_files_pdf.py -q
"""

# The fixtures are imported by name and taken as parameters by the tests.
# ruff: noqa: F811

from __future__ import annotations

import base64
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from pydantic_ai import BinaryContent, ToolReturn  # noqa: E402
from pydantic_ai.messages import ModelRequest, UserPromptPart  # noqa: E402

from agents import ariba_pdf  # noqa: E402
from agents.connectors import files_contract as fc  # noqa: E402
from agents.connectors import graph_files as gf  # noqa: E402
from agents.connectors import graph_files_pdf as gpdf  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.document_budget import RunDocumentBudget  # noqa: E402
from agents.registry import _short_tool_output  # noqa: E402
from agents.webchat.turn_prompt import TOOL_FILE_PLACEHOLDER  # noqa: E402
from tests import connectors_confirm_helpers as h  # noqa: E402
from tests.ariba_pdf_helpers import signed_pdf, unsigned_pdf  # noqa: E402
from tests.connectors_turn_helpers import (  # noqa: E402,F401
    ALICE,
    Script,
    ToolType,
    _clean,
    client,
    connect,
    orchestrator,
    stored_model_json,
    turn,
)
from tests.test_connectors_graph_files import (  # noqa: E402,F401
    DOWNLOAD,
    FILE_ID,
    ITEM_PATH,
    TOKEN,
    WEB_URL,
    Bearer,
    FakeDownload,
    FakeGraph,
    dl,
    graph,
    serve,
    tools,
)

NAME = "offer-marker-name-5521.pdf"
IDENTIFIER = f"tool:sharepoint:{FILE_ID}"


class Run:
    def __init__(self, run_id: str | None = "run-1") -> None:
        self.run_id = run_id


@pytest.fixture(autouse=True)
def _fresh_run_budget(monkeypatch):
    # One budget per process, shared by every SharePoint entry of a run: a
    # test starts with an empty one, whatever run ids the others used.
    monkeypatch.setattr(gpdf, "RUN_BUDGET", RunDocumentBudget())


def code(answer: Any) -> str:
    return answer["error"]["code"]


def binaries(answer: ToolReturn) -> list[BinaryContent]:
    return [c for c in answer.content if isinstance(c, BinaryContent)]


def downloads(dl: FakeDownload) -> int:
    return len(dl.requests)


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------
def test_graph_files_finds_this_module():
    assert gf._pdf_module() is gpdf


async def test_a_pdf_is_handed_to_the_model_as_one_binary_content(graph, dl):
    pdf = signed_pdf(unsigned_pdf(pages=2))
    serve(graph, dl, pdf, name=NAME)
    answer = await tools().files_read(Run(), FILE_ID)
    assert isinstance(answer, ToolReturn)
    files = binaries(answer)
    assert len(files) == 1
    assert files[0].identifier == IDENTIFIER and files[0].identifier.startswith(
        "tool:sharepoint:")
    assert files[0].media_type == "application/pdf" and files[0].data == pdf
    assert answer.return_value == {
        "id": FILE_ID, "name": NAME, "media_type": "application/pdf", "size": len(pdf),
        "web_url": WEB_URL, "pages": ariba_pdf.inspect(pdf)["pages"]}
    # Every text of the content is fixed (the id only): no name, no URL.
    texts = " ".join(c for c in answer.content if isinstance(c, str))
    assert NAME not in texts and "sharepoint.com" not in texts and FILE_ID in texts


async def test_the_activity_line_is_the_page_count(graph, dl):
    serve(graph, dl, unsigned_pdf(pages=3), name=NAME)
    answer = await tools().files_read(Run(), FILE_ID)
    read = next(a for a in fc.ACTIVITY if a.tool == fc.READ)
    assert read.summary(answer) == "files_read: pdf, 3 pages"
    assert read.summary(answer.return_value) == "files_read: pdf, 3 pages"


async def test_twenty_pages_pass_and_twenty_one_are_too_large(graph, dl):
    serve(graph, dl, unsigned_pdf(pages=20), name=NAME)
    assert isinstance(await tools().files_read(Run(), FILE_ID), ToolReturn)
    serve(graph, dl, unsigned_pdf(pages=21), name=NAME)
    answer = await tools().files_read(Run(), FILE_ID)
    assert code(answer) == "file_too_large"
    assert answer["error"]["rule"] == "at most 20 pages"
    assert answer["error"]["message"] == fc.ERROR_MESSAGES["file_too_large"]


async def test_a_decoy_page_tree_cannot_lower_the_page_count(graph, dl):
    pdf = unsigned_pdf(pages=25).replace(b"/Count 25", b"/Count 01")
    assert ariba_pdf.inspect(pdf)["pages"] == 1  # the tree lies ...
    serve(graph, dl, pdf, name=NAME)
    answer = await tools().files_read(Run(), FILE_ID)
    assert code(answer) == "file_too_large"  # ... the bound does not


async def test_a_pdf_whose_pages_cannot_be_told_is_unsupported(graph, dl):
    serve(graph, dl, b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF", name=NAME)
    assert code(await tools().files_read(Run(), FILE_ID)) == "unsupported_type"


async def test_a_file_named_pdf_that_is_not_one_is_unsupported_and_costs_nothing(graph, dl):
    t = tools()
    t.pdf_budget = RunDocumentBudget(max_documents=1)
    serve(graph, dl, b"plain words, not a PDF", name=NAME)
    assert code(await t.files_read(Run(), FILE_ID)) == "unsupported_type"
    serve(graph, dl, unsigned_pdf(pages=21), name=NAME)
    assert code(await t.files_read(Run(), FILE_ID)) == "file_too_large"
    serve(graph, dl, unsigned_pdf(), name=NAME)
    assert isinstance(await t.files_read(Run(), FILE_ID), ToolReturn)
    assert code(await t.files_read(Run(), FILE_ID)) == "document_budget"


async def test_a_pdf_under_another_name_is_handed_over_too(graph, dl):
    pdf = unsigned_pdf()
    serve(graph, dl, pdf, name="notes.txt")
    answer = await tools().files_read(Run(), FILE_ID)
    assert isinstance(answer, ToolReturn) and binaries(answer)[0].data == pdf


@pytest.mark.parametrize("name", [NAME, "notes.txt"])
async def test_start_other_than_0_is_refused_for_a_pdf(graph, dl, name):
    serve(graph, dl, unsigned_pdf(), name=name)
    answer = await tools().files_read(Run(), FILE_ID, start=5)
    assert code(answer) == "invalid_argument"
    assert answer["error"]["argument"] == "start"
    assert answer["error"]["rule"] == gpdf.START_RULE
    if name == NAME:
        assert downloads(dl) == 0  # refused before the download


# ---------------------------------------------------------------------------
# The run budget
# ---------------------------------------------------------------------------
async def test_the_seventh_pdf_of_a_run_is_refused_without_a_download(graph, dl):
    t = tools()
    serve(graph, dl, unsigned_pdf(), name=NAME)
    for _ in range(6):
        assert isinstance(await t.files_read(Run("r1"), FILE_ID), ToolReturn)
    before = downloads(dl)
    answer = await t.files_read(Run("r1"), FILE_ID)
    assert answer == fc.budget_error()
    assert answer["error"]["message"] == "This run has read as many documents as one run may."
    assert downloads(dl) == before
    # Another run has its own budget.
    assert isinstance(await t.files_read(Run("r2"), FILE_ID), ToolReturn)


async def test_the_pages_of_a_run_count_by_the_page_bound(graph, dl):
    t = tools()
    t.pdf_budget = RunDocumentBudget(max_pages=5)
    serve(graph, dl, unsigned_pdf(pages=3), name=NAME)
    assert isinstance(await t.files_read(Run(), FILE_ID), ToolReturn)
    assert code(await t.files_read(Run(), FILE_ID)) == "document_budget"
    serve(graph, dl, unsigned_pdf(pages=2), name=NAME)
    assert isinstance(await t.files_read(Run(), FILE_ID), ToolReturn)


async def test_a_listed_size_over_the_bytes_left_is_refused_before_the_download(graph, dl):
    t = tools()
    pdf = unsigned_pdf()
    t.pdf_budget = RunDocumentBudget(max_bytes=len(pdf) - 1)
    serve(graph, dl, pdf, name=NAME)
    assert code(await t.files_read(Run(), FILE_ID)) == "document_budget"
    assert downloads(dl) == 0


async def test_the_bytes_read_count_when_no_size_is_listed(graph, dl):
    t = tools()
    pdf = unsigned_pdf()
    t.pdf_budget = RunDocumentBudget(max_bytes=len(pdf) + len(pdf) // 2)
    graph.on("GET", ITEM_PATH, (200, _item_without_size()))
    dl.files[DOWNLOAD] = pdf
    assert isinstance(await t.files_read(Run(), FILE_ID), ToolReturn)
    assert code(await t.files_read(Run(), FILE_ID)) == "document_budget"
    assert downloads(dl) == 2  # only the bytes read could tell


def _item_without_size() -> dict[str, Any]:
    from tests.test_connectors_graph_files import item

    return item(NAME, size=None)


async def test_a_call_without_a_run_id_counts_per_entry_and_turn(graph, dl):
    serve(graph, dl, unsigned_pdf(), name=NAME)
    t = tools()
    t.pdf_budget = RunDocumentBudget(max_documents=1)
    assert isinstance(await t.files_read(Run(None), FILE_ID), ToolReturn)
    assert code(await t.files_read(Run(None), FILE_ID)) == "document_budget"
    # Without a run id, another toolset (another user's turn) is not this one.
    assert isinstance(await tools().files_read(Run(None), FILE_ID), ToolReturn)
    assert gpdf.budget_of(t) is t.pdf_budget


async def test_one_budget_per_run_shared_by_every_sharepoint_entry(graph, dl):
    # Two SharePoint entries in one turn are two toolsets; every PDF stays in
    # the run's context, so they draw on ONE budget of the run.
    serve(graph, dl, unsigned_pdf(), name=NAME)
    first, second = tools(), tools()
    assert gpdf.budget_of(first) is gpdf.budget_of(second) is gpdf.RUN_BUDGET
    for _ in range(4):
        assert isinstance(await first.files_read(Run("shared"), FILE_ID), ToolReturn)
    for _ in range(2):
        assert isinstance(await second.files_read(Run("shared"), FILE_ID), ToolReturn)
    before = downloads(dl)
    assert code(await second.files_read(Run("shared"), FILE_ID)) == "document_budget"
    assert code(await first.files_read(Run("shared"), FILE_ID)) == "document_budget"
    assert downloads(dl) == before
    # Another run of either entry has its own.
    assert isinstance(await second.files_read(Run("other"), FILE_ID), ToolReturn)


async def test_nothing_of_the_pdf_is_logged(graph, dl, caplog):
    caplog.set_level(logging.DEBUG)
    serve(graph, dl, unsigned_pdf(pages=21), name=NAME)
    await tools().files_read(Run(), FILE_ID)
    serve(graph, dl, unsigned_pdf(), name=NAME)
    await tools().files_read(Run(), FILE_ID)
    for secret in (NAME, TOKEN, "download.aspx", "SYNTHETIC-OFFER-TEXT"):
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# Through a web chat turn: the guard, the slug prefix and the stored history
# ---------------------------------------------------------------------------
@dataclass
class SharePointLike(ToolType):
    """The fake ``outlook_mail`` entry whose toolset is the real SharePoint
    read tools on the Graph double, declared as ``sharepoint`` declares them."""

    activity: tuple = fc.ACTIVITY

    def __hash__(self) -> int:
        return id(self)

    def build_toolset(self, ctx: Any) -> Any:
        self.contexts.append(ctx)
        return gf.toolset_for(gh.GraphClient(Bearer()), ctx)


async def test_a_web_chat_turn_gives_the_model_the_pdf_and_stores_none_of_it(
        client, monkeypatch, graph, dl, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setitem(h.ctypes.TYPES, "outlook_mail", SharePointLike())
    pdf = unsigned_pdf(pages=2)
    serve(graph, dl, pdf, name=NAME)
    row = await h.make_connector()
    await connect(ALICE, row)
    script = Script(("work_mail_files_read", {"file_id": FILE_ID}))
    orchestrator(monkeypatch, script)
    cid, events = await turn(client)

    # The model's next request holds the PDF itself.
    assert len(script.messages) == 2
    handed = [item for m in script.messages[1] if isinstance(m, ModelRequest)
              for p in m.parts if isinstance(p, UserPromptPart) and not isinstance(p.content, str)
              for item in p.content if isinstance(item, BinaryContent)]
    assert [(b.identifier, b.data) for b in handed] == [(IDENTIFIER, pdf)]

    # The stored history: the placeholder, the fixed line and the id; no bytes.
    stored = await stored_model_json(cid)
    assert base64.b64encode(pdf).decode()[:200] not in stored
    assert TOOL_FILE_PLACEHOLDER in stored
    assert '"not_kept":"files_read: pdf, 2 pages"' in stored and FILE_ID in stored
    assert NAME not in stored and "sharepoint.com" not in stored

    # The tool card shows the fixed line.
    outputs = [d.get("output") for e, d in events if e == "tool"]
    assert "files_read: pdf, 2 pages" in outputs
    assert _short_tool_output(type("R", (), {"tool_name": "work_mail_files_read",
                                             "content": {"id": FILE_ID, "pages": 2,
                                                         "media_type": "application/pdf"}})()
                              ) == "files_read: pdf, 2 pages"
    for secret in (NAME, TOKEN, "download.aspx"):
        assert secret not in caplog.text
