"""Supplier ids of ``builtin:ariba`` that are not of the accepted form
(``agents/ariba_suppliers.py``).

On a real realm about 8% of closed RFPs have invitation ids in the form of an
e-mail address; they used to be dropped from ``get_event``. Such a supplier
now gets an id of our own; the address never reaches an answer, an error, a
log line, the activity or the shelf; the tools resolve our id server-side.
Placeholder addresses only.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import httpx  # noqa: E402
import pytest  # noqa: E402

from agents.ariba_suppliers import (  # noqa: E402
    NO_BID_ROWS_NOTE,
    SUPPLIER_ID_CHARS,
    opaque_supplier_id,
    shown_ids,
    supplier_answer,
    supplier_segment,
    usable_invitation_id,
)
from agents.ariba_tools import (  # noqa: E402
    DocumentRef,
    _Upload,
    activity_summary,
    ariba_toolset,
    is_id,
)
from agents.document_shelf import DocumentShelf  # noqa: E402
from tests.ariba_helpers import (  # noqa: E402
    ATT_ALPHA,
    ATT_BETA,
    ATT_BUYER,
    BUYER_FILE,
    EVENT,
    FILE_A,
    FILE_B,
    PREFIX,
    SUPPLIER_A,
    SUPPLIER_NAME_A,
    FakeAriba,
    FakeResolver,
    FakeTime,
    J,
    attachment_term,
    bid_row,
    event,
    invitation,
    standard,
)
from tests.ariba_pdf_helpers import signed_pdf  # noqa: E402

MAIL_1 = "a.b@example.com"
MAIL_2 = "c-d_e@example.org"
NAME_1 = "Example Mail Supplier One"
NAME_2 = "Example Mail Supplier Two"
NOW_MS = 1_790_000_100_000
PINNED = {"destination": "ARIBA", "event_types": ["RFP"],
          "event_statuses": ["Pending Selection"]}


def mixed_invitations() -> dict[str, Any]:
    return {"payload": [
        invitation(SUPPLIER_A, SUPPLIER_NAME_A, bid=True),
        invitation(MAIL_1, NAME_1, bid=True),
        invitation(MAIL_2, NAME_2, bid=False),
        {**invitation("x", "Example Numbered Supplier", bid=False), "invitationId": 42},
        {"organization": {"name": "Example Unnamed Id Supplier"}},
    ]}


def mixed_bids() -> dict[str, Any]:
    return {"payload": [
        bid_row(SUPPLIER_A, "1000000001", []),
        bid_row(MAIL_1, "1000000001", [attachment_term(ATT_ALPHA, FILE_A)]),
    ]}


def mixed(fake: FakeAriba | None = None) -> FakeAriba:
    fake = standard(fake)
    fake.on(f"/events/{EVENT}", J(200, event(status="Pending Selection")))
    fake.on(f"/events/{EVENT}/supplierInvitations", J(200, mixed_invitations()))
    fake.on(f"/events/{EVENT}/supplierBids", J(200, mixed_bids()))
    pdf = lambda request: httpx.Response(  # noqa: E731
        200, content=signed_pdf(), headers={"content-type": "application/pdf"})
    fake.on(f"/events/{EVENT}/supplierBids/{MAIL_1}/attachments/Zx7Qa+Lm2/Pq9R=/content", pdf)
    return fake


def build(fake: FakeAriba, oauth: dict[str, Any] | None = None, shelf=None):
    clock = FakeTime()
    return ariba_toolset(
        oauth or {"destination": "ARIBA"}, auth_mode="destination", resolver=FakeResolver(),
        transport=fake.transport(), sleep=clock.sleep, clock=clock.clock,
        wall=lambda: NOW_MS / 1000, shelf=shelf)


async def call(toolset, name: str, *args) -> Any:
    tool = toolset.tools[name]
    if tool.takes_ctx:
        args = (SimpleNamespace(run_id="run-1"), *args)
    return await tool.function(*args)


def no_address(value: Any) -> None:
    text = value if isinstance(value, str) else json.dumps(value, default=repr)
    for secret in (MAIL_1, MAIL_2, "example.com", "example.org", "@"):
        assert secret not in text, secret


# -- the id ----------------------------------------------------------------------

def test_our_id_has_the_accepted_form_and_is_stable():
    ours = opaque_supplier_id(EVENT, MAIL_1)
    assert re.fullmatch(rf"s[0-9a-f]{{{SUPPLIER_ID_CHARS}}}", ours) and is_id(ours)
    assert ours == opaque_supplier_id(EVENT, MAIL_1)
    assert ours != opaque_supplier_id("Doc100200301", MAIL_1)
    assert ours != opaque_supplier_id(EVENT, MAIL_2)


@pytest.mark.parametrize("value, usable", [
    (MAIL_1, True), ("x" * 256, True), ("Some_Supplier/1", True),
    ("", False), ("x" * 257, False), (42, False), (None, False), ("a\nb", False),
    ("a​b", False), ("a b", False), ("a b", False), ("..", False), (".", False),
])
def test_a_usable_invitation_id(value, usable):
    assert usable_invitation_id(value) is usable


def test_shown_ids_keep_normal_ids_and_map_the_others():
    shown = shown_ids(EVENT, [SUPPLIER_A, MAIL_1, MAIL_2])
    assert shown[SUPPLIER_A] == SUPPLIER_A
    assert shown[MAIL_1] == opaque_supplier_id(EVENT, MAIL_1)
    assert shown[MAIL_2] == opaque_supplier_id(EVENT, MAIL_2)


def test_our_id_lengthens_rather_than_take_a_real_id_of_the_event():
    squatter = opaque_supplier_id(EVENT, MAIL_1)
    shown = shown_ids(EVENT, [squatter, MAIL_1])
    assert shown[squatter] == squatter
    assert shown[MAIL_1] == opaque_supplier_id(EVENT, MAIL_1, length=SUPPLIER_ID_CHARS + 2)


def test_collisions_lengthen_whatever_the_order():
    mails = [f"user{n}@example.com" for n in range(60)]
    first = shown_ids(EVENT, mails, start=1)
    assert len(set(first.values())) == 60 and all(is_id(v) for v in first.values())
    for seed in range(5):
        again = list(mails)
        random.Random(seed).shuffle(again)
        assert shown_ids(EVENT, again, start=1) == first


def test_the_real_id_is_one_path_segment_with_a_literal_at():
    assert supplier_segment(MAIL_1) == MAIL_1
    assert supplier_segment("a/b@x") == "a%2Fb@x"
    assert supplier_segment("a?b#c%d") == "a%3Fb%23c%25d"


# -- the tools -------------------------------------------------------------------

async def test_get_event_lists_every_supplier_without_the_address():
    toolset = build(mixed(), PINNED)
    got = await call(toolset, "get_event", EVENT)
    suppliers = got["suppliers"]
    assert [s["supplier"] for s in suppliers] == [
        SUPPLIER_A, opaque_supplier_id(EVENT, MAIL_1), opaque_supplier_id(EVENT, MAIL_2),
        None, None]
    assert [s["name"] for s in suppliers][1:] == [
        NAME_1, NAME_2, "Example Numbered Supplier", "Example Unnamed Id Supplier"]
    # A normal row is as before: no new key.
    assert "not_checked" not in suppliers[0] and "not_checked" not in suppliers[1]
    assert suppliers[3]["not_checked"] is True and suppliers[4]["not_checked"] is True
    assert got["suppliers_invited"] == 5
    no_address(got)
    assert activity_summary("get_event", got) == "get_event: 5 suppliers, 2 responded"


async def test_an_unpinned_get_event_lists_them_too():
    toolset = build(mixed())
    got = await call(toolset, "get_event", EVENT)
    assert len(got["suppliers"]) == 5 and "suppliers_invited" not in got
    no_address(got)


async def test_list_and_read_documents_by_our_id(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    fake = mixed()
    shelf = DocumentShelf()
    toolset = build(fake, PINNED, shelf=shelf)
    ours = (await call(toolset, "get_event", EVENT))["suppliers"][1]["supplier"]
    listed = await call(toolset, "list_documents", EVENT, ours)
    (doc,) = listed["documents"]
    assert doc["file_name"] == FILE_A and doc["readable"] is True
    no_address(listed)
    answer = await call(toolset, "read_document", EVENT, ours, doc["document_id"])
    no_address(answer.return_value)
    no_address(answer.content[0])
    download = fake.requests[-1]
    assert download.url.host == "ariba.example.test"
    assert download.url.raw_path.startswith(
        f"{PREFIX}/events/{EVENT}/supplierBids/{MAIL_1}/attachments/".encode())
    # The shelf holds our id, so upload_document finds it under what the model holds.
    kept = shelf.get(EVENT, ours, doc["document_id"])
    assert kept is not None and kept.supplier == ours and kept.supplier_name == NAME_1
    no_address(caplog.text)
    assert "@" not in repr(kept)


async def test_a_mixed_event_with_documents_on_both_kinds_of_supplier():
    """Normal and e-mail ids in one event, all three tools: each supplier gets
    exactly its own rows of the event-wide supplierBids answer (the filter
    compares the RESOLVED real id, exactly as Ariba sends it), and the buyer's
    document repeated in both rows is recognised across the two kinds."""
    fake = mixed()
    fake.on(f"/events/{EVENT}/supplierBids", J(200, {"payload": [
        bid_row(SUPPLIER_A, "1000000001", [attachment_term(ATT_BETA, FILE_B)]),
        bid_row(SUPPLIER_A, "1000000002", [attachment_term(
            ATT_BUYER, BUYER_FILE, field_id="BUYERDOC")]),
        bid_row(MAIL_1, "1000000001", [attachment_term(ATT_ALPHA, FILE_A)]),
        bid_row(MAIL_1, "1000000002", [attachment_term(
            ATT_BUYER, BUYER_FILE, field_id="BUYERDOC")]),
    ]}))
    pdf = lambda request: httpx.Response(  # noqa: E731
        200, content=signed_pdf(), headers={"content-type": "application/pdf"})
    fake.on(f"/events/{EVENT}/supplierBids/{SUPPLIER_A}/attachments/Bt4Yw+Kn8Hd3Fs0/content",
            pdf)
    toolset = build(fake, PINNED)
    suppliers = (await call(toolset, "get_event", EVENT))["suppliers"]
    ours = suppliers[1]["supplier"]
    normal = await call(toolset, "list_documents", EVENT, SUPPLIER_A)
    odd = await call(toolset, "list_documents", EVENT, ours)
    assert [(d["file_name"], d["buyer_document"]) for d in normal["documents"]] == [
        (FILE_B, False), (BUYER_FILE, True)]
    assert [(d["file_name"], d["buyer_document"]) for d in odd["documents"]] == [
        (FILE_A, False), (BUYER_FILE, True)]
    no_address(odd)
    # A supplier without bid rows lists nothing (not another supplier's files).
    other = await call(toolset, "list_documents", EVENT, suppliers[2]["supplier"])
    assert other == {"documents": []}
    read_normal = await call(toolset, "read_document", EVENT, SUPPLIER_A,
                             normal["documents"][0]["document_id"])
    read_odd = await call(toolset, "read_document", EVENT, ours,
                          odd["documents"][0]["document_id"])
    assert read_normal.return_value["format"] == read_odd.return_value["format"] == "pdf"
    paths = [r.url.raw_path for r in fake.requests if r.url.path.endswith("/content")]
    assert paths[0].startswith(f"{PREFIX}/events/{EVENT}/supplierBids/{SUPPLIER_A}/".encode())
    assert paths[1].startswith(f"{PREFIX}/events/{EVENT}/supplierBids/{MAIL_1}/".encode())


async def test_a_normal_id_is_compared_exactly():
    # SUPPLIER_A's rows in another case are another supplier's: not taken.
    fake = mixed()
    fake.on(f"/events/{EVENT}/supplierBids", J(200, {"payload": [
        bid_row(SUPPLIER_A.lower(), "1000000001", [attachment_term(ATT_ALPHA, FILE_A)]),
    ]}))
    toolset = build(fake, PINNED)
    await call(toolset, "get_event", EVENT)
    listed = await call(toolset, "list_documents", EVENT, SUPPLIER_A)
    assert listed["documents"] == []


async def test_an_address_id_in_another_case_in_the_bids_is_matched_case_folded():
    fake = mixed()
    upper = MAIL_1.upper()
    fake.on(f"/events/{EVENT}/supplierBids", J(200, {"payload": [
        bid_row(upper, "1000000001", [attachment_term(ATT_ALPHA, FILE_A)]),
    ]}))
    fake.on(f"/events/{EVENT}/supplierBids/{upper}/attachments/Zx7Qa+Lm2/Pq9R=/content",
            lambda request: httpx.Response(200, content=signed_pdf(),
                                           headers={"content-type": "application/pdf"}))
    toolset = build(fake, PINNED)
    ours = (await call(toolset, "get_event", EVENT))["suppliers"][1]["supplier"]
    listed = await call(toolset, "list_documents", EVENT, ours)
    assert [d["file_name"] for d in listed["documents"]] == [FILE_A]
    assert "note" not in listed
    read = await call(toolset, "read_document", EVENT, ours,
                      listed["documents"][0]["document_id"])
    assert "error" not in getattr(read, "return_value", read)
    # The download is a supplierBids resource: it names the supplier as the bid rows do.
    assert fake.requests[-1].url.raw_path.startswith(
        f"{PREFIX}/events/{EVENT}/supplierBids/{upper}/".encode())


async def test_case_folding_is_refused_when_it_names_two_invitations():
    fake = mixed()
    twins = mixed_invitations()
    twins["payload"].append(invitation(MAIL_1.replace("a", "A", 1), "Example Twin", bid=True))
    fake.on(f"/events/{EVENT}/supplierInvitations", J(200, twins))
    fake.on(f"/events/{EVENT}/supplierBids", J(200, {"payload": [
        bid_row(MAIL_1.upper(), "1000000001", [attachment_term(ATT_ALPHA, FILE_A)]),
    ]}))
    toolset = build(fake, PINNED)
    ours = (await call(toolset, "get_event", EVENT))["suppliers"][1]["supplier"]
    listed = await call(toolset, "list_documents", EVENT, ours)
    assert listed["documents"] == [] and listed["note"] == NO_BID_ROWS_NOTE


async def test_a_responding_supplier_without_bid_rows_is_said_so():
    fake = mixed()
    fake.on(f"/events/{EVENT}/supplierBids", J(200, {"payload": [
        bid_row(SUPPLIER_A, "1000000001", [attachment_term(ATT_ALPHA, FILE_A)])]}))
    toolset = build(fake, PINNED)
    suppliers = (await call(toolset, "get_event", EVENT))["suppliers"]
    responded = await call(toolset, "list_documents", EVENT, suppliers[1]["supplier"])
    assert responded == {"documents": [], "note": NO_BID_ROWS_NOTE}
    no_address(responded)
    # A supplier that did not respond: just no documents, as before.
    silent = await call(toolset, "list_documents", EVENT, suppliers[2]["supplier"])
    assert silent == {"documents": []}


@pytest.mark.parametrize("name, replaced", [
    (MAIL_2, True), (MAIL_2.upper(), True), ("other.person@example.net", True),
    (" x@example.net ", True), ("Example Supplier", False),
    ("Example Supplier (sales@example.net)", False), ("a@b", False),
])
async def test_a_name_that_is_an_address_is_replaced(name, replaced):
    fake = mixed()
    rows = mixed_invitations()
    rows["payload"][2]["organization"]["name"] = name
    fake.on(f"/events/{EVENT}/supplierInvitations", J(200, rows))
    shelf = DocumentShelf()
    toolset = build(fake, PINNED, shelf=shelf)
    supplier = (await call(toolset, "get_event", EVENT))["suppliers"][2]
    if replaced:
        assert supplier["name"] == f"(supplier without a name, {supplier['supplier']})"
        assert "@" not in json.dumps(supplier)
    else:
        assert supplier["name"] == name


async def test_an_unknown_id_reads_the_invitations_at_most_every_30_seconds():
    fake = mixed()
    toolset = build(fake, PINNED)
    clock = toolset.ariba_client._clock.__self__
    stranger = opaque_supplier_id(EVENT, "z@example.net")
    invitations_read = lambda: sum(  # noqa: E731
        r.url.path.endswith("/supplierInvitations") for r in fake.requests)
    await call(toolset, "get_event", EVENT)
    assert invitations_read() == 1
    for _ in range(3):
        result = await call(toolset, "list_documents", EVENT, stranger)
        assert result["error"]["code"] == "unknown_supplier"
    assert invitations_read() == 1
    clock.now += 31
    await call(toolset, "list_documents", EVENT, stranger)
    assert invitations_read() == 2


def test_no_object_that_holds_a_real_id_shows_it_in_its_repr():
    upload = _Upload(supplier=MAIL_1, attachment_id=ATT_ALPHA, item_id="1", field_id="F",
                     alternative_id="", question=None, file_name="f.pdf",
                     content_type=None, size=None)
    ref = DocumentRef(event_id=EVENT, supplier="s0", invitation_id=MAIL_1, document_id="d1",
                      attachment_id=ATT_ALPHA, item_id="1", field_id="F", alternative_id="",
                      content_type=None, size=None, file_name="f.pdf")
    _, ids = supplier_answer(EVENT, mixed_invitations()["payload"])
    for value in (upload, ref, ids):
        assert MAIL_1 not in repr(value) and "example" not in repr(value), repr(value)


async def test_the_client_tables_do_not_show_a_real_id():
    toolset = build(mixed(), PINNED)
    await call(toolset, "get_event", EVENT)
    client = toolset.ariba_client
    assert MAIL_1 not in repr(client._invited) and MAIL_1 not in repr(client._supplier_names)


async def test_after_a_restart_our_id_is_resolved_by_reading_the_invitations_again():
    fake = mixed()
    first = build(fake, PINNED)
    ours = (await call(first, "get_event", EVENT))["suppliers"][1]["supplier"]
    doc = (await call(first, "list_documents", EVENT, ours))["documents"][0]["document_id"]
    fake.requests.clear()
    second = build(fake, PINNED)  # a new process: nothing in memory
    answer = await call(second, "read_document", EVENT, ours, doc)
    assert answer.return_value["format"] == "pdf"
    assert f"/events/{EVENT}/supplierInvitations" in [
        r.url.path[len(PREFIX):] for r in fake.requests]


async def test_an_id_that_is_not_invited_is_unknown_supplier_without_echo():
    fake = mixed()
    toolset = build(fake, PINNED)
    stranger = opaque_supplier_id(EVENT, "z@example.net")
    result = await call(toolset, "list_documents", EVENT, stranger)
    assert result["error"]["code"] == "unknown_supplier"
    assert stranger not in json.dumps(result)


async def test_a_supplier_never_shown_cannot_be_reached_by_its_address():
    toolset = build(mixed(), PINNED)
    result = await call(toolset, "list_documents", EVENT, MAIL_1)
    assert result["error"]["code"] == "invalid_id"
    no_address(result)
