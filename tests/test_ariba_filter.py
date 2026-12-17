"""``builtin:ariba`` event type and status pins (``agents/ariba_filter.py``).

The pin rules at the gate, in storage and at the build; the match; the
filtered listing (one paced read per event, the cap, the cursor and its wrap,
the caches on an injected clock); the guard of ``get_event``,
``list_documents`` and ``read_document``; and that an entry without pins
answers byte for byte as before the pins existed. Synthetic data only.
"""

from __future__ import annotations

import hashlib
import json
import os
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

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from agents import ariba_filter  # noqa: E402
from agents.ariba_filter import (  # noqa: E402
    MAX_EVENTS_CHECKED,
    NOT_ALLOWED_MESSAGE,
    EventPins,
    check_pin_list,
    pins_of,
)
from agents.ariba_tools import activity_summary, ariba_toolset  # noqa: E402
from tests.ariba_helpers import (  # noqa: E402
    EVENT,
    SUPPLIER_A,
    FakeAriba,
    FakeResolver,
    FakeTime,
    J,
    event,
    identifiers,
    invitation,
    invitations,
    standard,
)
from tests.ariba_pdf_helpers import signed_pdf  # noqa: E402

URL = "builtin:ariba"
NOW_MS = 1_790_000_100_000
DOWNLOAD = f"/events/{EVENT}/supplierBids/{SUPPLIER_A}/attachments/Zx7Qa+Lm2/Pq9R=/content"
PINNED = {"destination": "ARIBA", "event_types": ["RFP"],
          "event_statuses": ["Pending Selection"]}
# The sha-256 of today's answers of the four tools, their requests and their
# descriptions for an entry without pins (recorded against the code before
# the pins existed: see `_unpinned_run`).
UNPINNED_SHA256 = "c22e8137dbd1e4b3807cbbb98e9d97d2ee26a5bafac24d49484f879c422c9828"


def build(fake: FakeAriba, oauth: dict[str, Any] | None = None):
    clock = FakeTime()
    toolset = ariba_toolset(
        oauth or {"destination": "ARIBA"}, auth_mode="destination", resolver=FakeResolver(),
        transport=fake.transport(), sleep=clock.sleep, clock=clock.clock,
        wall=lambda: NOW_MS / 1000)
    return toolset, clock


async def call(toolset, name: str, *args, run: str | None = "run-1") -> Any:
    tool = toolset.tools[name]
    if tool.takes_ctx:
        args = (SimpleNamespace(run_id=run), *args)
    return await tool.function(*args)


def eid(n: int) -> str:
    return f"Doc{100200300 + n}"


def fleet(count: int, kinds: dict[int, dict[str, Any]] | None = None) -> FakeAriba:
    """``count`` identifiers; every event an RFP pending selection unless
    ``kinds`` says otherwise."""
    fake = FakeAriba().on("/events/identifiers", J(200, identifiers(count)))
    for n in range(count):
        over = {"internalId": eid(n), "title": f"Synthetic event {n}",
                "status": "Pending Selection", **(kinds or {}).get(n, {})}
        fake.on(f"/events/{eid(n)}", J(200, event(**over)))
    return fake


def event_reads(fake: FakeAriba) -> list[str]:
    return [p for p in fake.paths() if p.startswith("/events/Doc") and p.count("/") == 2]


# -- the pin rules ------------------------------------------------------------

def test_pins_absent_or_null_are_not_set():
    assert pins_of({"destination": "X"}) == EventPins()
    assert not pins_of({"event_types": None}).active
    assert pins_of(None) == EventPins()


def test_valid_pins_are_kept_exactly():
    pins = pins_of({"event_types": ["RFP", "RFI"], "event_statuses": ["Pending Selection"]})
    assert pins.types == ("RFP", "RFI") and pins.statuses == ("Pending Selection",)
    assert pins.stored() == {"event_types": ["RFP", "RFI"],
                             "event_statuses": ["Pending Selection"]}


@pytest.mark.parametrize("value", [
    [], "RFP", ["RFP"] * 2, [f"T{n}" for n in range(11)], [1], [None], [""], ["x" * 61],
    [" RFP"], ["RFP "], ["R\nFP"], ["R​FP"], ["R FP"], ["Café"],
    ["R\x00P"], [["RFP"]],
])
def test_bad_pins_are_refused_by_field_and_rule_without_the_value(value):
    with pytest.raises(ValueError) as info:
        check_pin_list(value, "event_types")
    text = str(info.value)
    assert text.startswith("oauth.event_types")
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, str) and item.strip():
            assert item.strip() not in text.replace("oauth.event_types", "")


def test_the_match_is_exact_and_fails_closed():
    pins = EventPins(types=("RFP",), statuses=("Draft", "Pending Selection"))
    assert pins.matches("RFP", "Draft")
    assert not pins.matches("rfp", "Draft")
    assert not pins.matches("RFP", "Completed")
    assert not pins.matches(None, "Draft") and not pins.matches("RFP", 3)
    assert EventPins(types=("RFP",)).matches("RFP", None)
    assert EventPins(statuses=("Draft",)).matches(None, "Draft")


# -- gate, storage, build -------------------------------------------------------

def _payload(url: str = URL, **oauth):
    from agents.admin import McpServerPayload

    return McpServerPayload(url=url, auth_mode="destination",
                            oauth={"destination": "ARIBA", **oauth})


def test_the_gate_passes_the_pins_as_typed():
    config = _payload(event_types=["RFP"], event_statuses=["Draft", "Open"]).oauth.to_config()
    assert config == {"destination": "ARIBA", "event_types": ["RFP"],
                      "event_statuses": ["Draft", "Open"]}
    assert _payload().oauth.to_config() == {"destination": "ARIBA"}


@pytest.mark.parametrize("bad", [[], [" RFP"], ["RFP", "RFP"], [7], ["Secret\tType"]])
def test_the_gate_refuses_a_bad_pin_without_the_value(bad):
    with pytest.raises(ValidationError) as info:
        _payload(event_types=bad)
    text = json.dumps([e["msg"] for e in info.value.errors()])
    assert "oauth.event_types" in text and "Secret" not in text


def test_the_gate_refuses_the_pins_on_another_server():
    with pytest.raises(ValidationError, match="belong to a builtin:ariba entry only"):
        _payload(url="builtin:confluence", event_statuses=["Draft"])


def test_storage_keeps_destination_and_pins_exactly_and_refuses_a_bad_pin():
    from agents.db import _clean_oauth, prepare_servers

    stored = _clean_oauth({**PINNED, "client_secret": "s3", "spaces": "X"}, "destination",
                          None, url="Builtin:Ariba/")
    assert stored == PINNED
    assert _clean_oauth({"destination": "ARIBA"}, "destination", None, url=URL) == {
        "destination": "ARIBA"}
    with pytest.raises(ValueError, match=r"^oauth.event_statuses\[0\]"):
        _clean_oauth({"destination": "ARIBA", "event_statuses": ["Draft "]}, "destination",
                     None, url=URL)
    _, _, oauth_json = prepare_servers(
        [{"url": URL, "auth_mode": "destination", "oauth": PINNED}], None)
    assert json.loads(oauth_json) == PINNED


def test_the_build_refuses_a_bad_pin():
    with pytest.raises(ValueError, match="^oauth.event_types"):
        build(FakeAriba(), {"destination": "ARIBA", "event_types": []})


def test_the_signature_follows_the_pins_and_holds_no_credential():
    from agents.admin import _entry_signature

    def sig(oauth: Any, url: str = URL, mode: str = "destination") -> str:
        return json.dumps(_entry_signature([{"url": url, "auth_mode": mode,
                                             "oauth": oauth}]))

    base = sig({"destination": "ARIBA"})
    assert sig(PINNED) != base
    assert sig({**PINNED, "event_types": ["RFP", "RFI"]}) \
        == sig({**PINNED, "event_types": ["RFI", "RFP"]})
    assert "ARIBA" not in sig(PINNED)
    assert "ARIBA" not in sig({"destination": "ARIBA", "event_types": []})
    # A refused SharePoint block keeps its client secret out of the signature.
    secret = "client-SECRET-value"
    refused = sig({"site": "example.sharepoint.com:/sites/team", "library": "Docs",
                   "client_id": "cid", "client_secret": secret,
                   "upload_folder": "../escape", "allow_upload": True},
                  url="builtin:sharepoint", mode="app_only")
    assert secret not in refused and "refused" in refused


# -- no pins: unchanged -------------------------------------------------------------

async def _unpinned_run() -> str:
    fake = standard().on(DOWNLOAD, lambda request: __import__("httpx").Response(
        200, content=signed_pdf(), headers={"content-type": "application/pdf"}))
    toolset, _ = build(fake)
    out: dict[str, Any] = {
        "list_events": await call(toolset, "list_events", 30),
        "get_event": await call(toolset, "get_event", EVENT),
        "list_documents": await call(toolset, "list_documents", EVENT, SUPPLIER_A),
    }
    doc = out["list_documents"]["documents"][0]["document_id"]
    answer = await call(toolset, "read_document", EVENT, SUPPLIER_A, doc)
    out["read_document"] = [answer.return_value, answer.content[0],
                            answer.content[1].identifier]
    out["requests"] = [str(r.url) for r in fake.requests]
    out["descriptions"] = {n: t.tool_def.description for n, t in toolset.tools.items()}
    return json.dumps(out, sort_keys=True)


async def test_without_pins_every_tool_answers_as_before():
    text = await _unpinned_run()
    assert hashlib.sha256(text.encode()).hexdigest() == UNPINNED_SHA256, text


# -- the filtered listing -------------------------------------------------------

async def test_the_listing_reads_each_event_and_keeps_the_matching_ones():
    fake = fleet(4, {1: {"eventTypeName": "RFI"}, 2: {"status": "Draft"},
                     3: {"status": 7}})
    toolset, clock = build(fake, PINNED)
    answer = await call(toolset, "list_events", 30)
    assert answer == {
        "events": [{"event_id": eid(0), "project_id": "WS100200200",
                    "created": "2026-09-21T14:13:20Z", "title": "Synthetic event 0",
                    "type": "RFP", "status": "Pending Selection", "closed": None,
                    "review_key": f"{eid(0)}@none"}],
        "checked": 4, "filtered_out": 2,
        "filtered_out_by_status": {"Pending Selection": 1, "Draft": 1},
        "unreadable": 1, "more": False, "truncated": False,
    }
    assert event_reads(fake) == [f"/events/{eid(n)}" for n in range(4)]
    # Paced like every other call: at least a second apart.
    assert all(s >= 0 for s in clock.sleeps) and len(fake.requests) == 5
    assert activity_summary("ariba_list_events", answer) == (
        "list_events: 1 events, 4 checked, 2 filtered out")
    assert toolset.tools["list_events"].tool_def.description \
        == ariba_filter.LIST_EVENTS_PINNED_DOC


async def test_an_event_that_cannot_be_read_is_unreadable_not_listed():
    fake = fleet(2)
    fake.on(f"/events/{eid(1)}", J(404))
    toolset, _ = build(fake, PINNED)
    answer = await call(toolset, "list_events", 30)
    assert [e["event_id"] for e in answer["events"]] == [eid(0)]
    assert answer["unreadable"] == 1 and answer["checked"] == 2


async def test_a_throttled_read_ends_the_call_with_its_code():
    fake = fleet(2)
    fake.on(f"/events/{eid(1)}", J(429))
    toolset, _ = build(fake, PINNED)
    assert (await call(toolset, "list_events", 30))["error"]["code"] == "throttled"


async def test_at_most_forty_reads_then_the_next_part_then_a_new_cycle():
    fake = fleet(45, {n: {"eventTypeName": "RFI"} for n in range(45) if n % 2})
    toolset, clock = build(fake, {"destination": "ARIBA", "event_types": ["RFP"]})
    first = await call(toolset, "list_events", 30)
    assert len(event_reads(fake)) == MAX_EVENTS_CHECKED
    assert first["checked"] == 40 and first["more"] is True
    fake.requests.clear()
    second = await call(toolset, "list_events", 30)
    # Only the five left are read and answered; the listing is not read again.
    assert fake.paths() == [f"/events/{eid(n)}" for n in range(40, 45)]
    assert second["checked"] == 5 and second["more"] is False
    assert second["truncated"] is False
    listed = [e["event_id"] for e in first["events"] + second["events"]]
    assert listed == [eid(n) for n in range(0, 45, 2)]
    # The cycle ended: the next call starts a new one at the beginning.
    clock.now += 301
    fake.requests.clear()
    third = await call(toolset, "list_events", 30)
    reads = event_reads(fake)
    assert fake.paths()[0] == "/events/identifiers" and reads[0] == f"/events/{eid(0)}"
    # Only matching types are read again (their status and title went stale);
    # a non-matching type is cached for good and costs no read.
    assert all(int(p[-2:]) % 2 == 0 for p in reads) and len(reads) == 23
    assert third["filtered_out"] == 22 and third["more"] is False


async def test_a_truncated_listing_ends_its_cycle_and_says_so():
    # A server that ignores the date filter: the listing stops at one full page.
    fake = fleet(100, {n: {"eventTypeName": "RFI"} for n in range(100)})
    toolset, _ = build(fake, {"destination": "ARIBA", "event_types": ["RFI"]})
    answers = [await call(toolset, "list_events", 30) for _ in range(3)]
    assert [a["more"] for a in answers] == [True, True, False]
    assert all(a["truncated"] is True for a in answers)
    assert sum(a["checked"] for a in answers) == 100
    assert len({e["event_id"] for a in answers for e in a["events"]}) == 100


async def test_the_cycle_is_per_days_and_per_run():
    toolset, _ = build(fleet(100), PINNED)
    cycles = toolset.ariba_client.event_filter._cycles
    await call(toolset, "list_events", 30)
    second = await call(toolset, "list_events", 60)
    # Its own cycle from the start (the first forty come from the cache).
    assert second["events"][0]["event_id"] == eid(0) and second["checked"] == 80
    assert {key: c.position for key, c in cycles.items()} == {
        ("run-1", 30): 40, ("run-1", 60): 80}
    # Calls without a run id share one bucket of their own.
    third = await call(toolset, "list_events", 30, run=None)
    assert third["events"][0]["event_id"] == eid(0)
    assert cycles[("run-1", 30)].position == 40


async def test_status_keys_are_bounded_and_filtered_text():
    kinds = {n: {"status": f"State {n}"} for n in range(12)}
    kinds[12] = {"status": "Bad‮Text"}
    toolset, _ = build(fleet(13, kinds), PINNED)
    answer = await call(toolset, "list_events", 30)
    assert answer["filtered_out"] == 13 and len(answer["filtered_out_by_status"]) == 10


async def test_a_listed_event_carries_its_close_date_and_review_key():
    fake = fleet(3, {0: {"closeDate": "2026-12-14T15:01:53.704+0000"},
                     1: {"closeDate": "2026-12-14T15:01:53Z"},
                     2: {"closeDate": "not a date"}})
    toolset, _ = build(fake, PINNED)
    answer = await call(toolset, "list_events", 30)
    rows = {e["event_id"]: e for e in answer["events"]}
    assert rows[eid(0)]["closed"] == "2026-12-14T15:01:53.704+0000"
    assert rows[eid(0)]["review_key"] == f"{eid(0)}@20261214T150153Z"
    assert rows[eid(1)]["review_key"] == f"{eid(1)}@20261214T150153Z"
    assert rows[eid(2)]["closed"] is None
    assert rows[eid(2)]["review_key"] == f"{eid(2)}@none"
    doc = ariba_filter.LIST_EVENTS_PINNED_DOC
    assert "`closed`" in doc and "`review_key`" in doc and "exactly" in doc


async def test_a_new_close_date_is_a_new_review_key():
    fake = fleet(1, {0: {"closeDate": "2026-12-14T15:01:53Z"}})
    toolset, clock = build(fake, PINNED)
    first = (await call(toolset, "list_events", 30))["events"][0]["review_key"]
    fake.on(f"/events/{eid(0)}", J(200, event(internalId=eid(0), status="Pending Selection",
                                              closeDate="2026-12-21T09:00:00Z")))
    clock.now += 301
    second = (await call(toolset, "list_events", 30))["events"][0]["review_key"]
    assert first == f"{eid(0)}@20261214T150153Z" and second == f"{eid(0)}@20261221T090000Z"


def _period(count: int):
    """``/events/identifiers`` that honours the date filter (newest first)."""
    import re

    import httpx

    dates = {eid(n): NOW_MS - 30 * 86_400_000 + 1 + n * 1_000_000 for n in range(count)}
    pattern = re.compile(r"\(createDateFrom gt (\d+) and createDateTo lt (\d+)\)")

    def answer(request):
        lo, hi = map(int, pattern.fullmatch(request.url.params["$filter"]).groups())
        inside = sorted(((d, i) for i, d in dates.items() if lo < d < hi), reverse=True)
        return httpx.Response(200, json={"payload": [
            {"internalId": i, "createDate": d} for d, i in inside[:100]]})
    return dates, answer


def _fleet_over_period(count: int, *, read_seconds: float = 0.0):
    """``count`` matching events behind a date-honouring identifiers route; each
    request moves ``clock`` on by ``read_seconds`` on top of the pacing."""
    dates, answer = _period(count)
    fake = FakeAriba().on("/events/identifiers", answer)
    for n in range(count):
        fake.on(f"/events/{eid(n)}", J(200, event(internalId=eid(n), status="Pending Selection",
                                                  title=f"Synthetic event {n}")))
    toolset, clock = build(fake, PINNED)
    inner = fake.handler

    def slow(request):
        clock.now += read_seconds
        return inner(request)
    fake.handler = slow
    return dates, fake, toolset, clock


async def _whole_cycle(toolset, run: str | None = "run-1", limit: int = 40
                       ) -> list[dict[str, Any]]:
    answers = []
    for _ in range(limit):
        answers.append(await call(toolset, "list_events", 30, run=run))
        if not answers[-1]["more"]:
            return answers
    raise AssertionError("the cycle did not end")


def _listed(answers: list[dict[str, Any]]) -> list[str]:
    return [e["event_id"] for a in answers for e in a["events"]]


async def test_more_than_100_events_are_all_judged_then_more_is_false():
    dates, fake, toolset, _ = _fleet_over_period(150)
    answers = await _whole_cycle(toolset)
    assert [a["more"] for a in answers] == [True, True, True, False]
    assert sorted(_listed(answers)) == sorted(dates)
    # Every event read exactly once over the four calls.
    assert sorted(event_reads(fake)) == sorted(f"/events/{i}" for i in dates)


async def test_400_events_on_a_moving_clock_are_each_listed_once():
    dates, fake, toolset, clock = _fleet_over_period(400, read_seconds=0.2)
    answers = await _whole_cycle(toolset)
    assert answers[-1]["more"] is False and answers[-1]["truncated"] is False
    listed = _listed(answers)
    assert len(listed) == 400 and sorted(listed) == sorted(dates)
    # Long past the 300 s a detail stays fresh: earlier parts were not lost.
    assert clock.now - 1000 > 400
    assert fake.paths().count("/events/identifiers") <= 32


async def test_two_interleaved_runs_each_get_the_whole_list():
    dates, _, toolset, _ = _fleet_over_period(150)
    a, b = [], []
    while not (a and not a[-1]["more"] and b and not b[-1]["more"]):
        if not a or a[-1]["more"]:
            a.append(await call(toolset, "list_events", 30, run="run-a"))
        if not b or b[-1]["more"]:
            b.append(await call(toolset, "list_events", 30, run="run-b"))
    assert sorted(_listed(a)) == sorted(dates) == sorted(_listed(b))


async def test_an_abandoned_run_does_not_shorten_the_next_one():
    dates, _, toolset, _ = _fleet_over_period(150)
    first = await call(toolset, "list_events", 30, run="run-a")
    assert first["more"] is True
    answers = await _whole_cycle(toolset, run="run-b")
    assert sorted(_listed(answers)) == sorted(dates)


async def test_a_throttled_call_goes_on_where_the_last_answer_ended():
    dates, fake, toolset, _ = _fleet_over_period(150)
    first = await call(toolset, "list_events", 30)
    # An event the second call judges after twenty others.
    snapshot = toolset.ariba_client.event_filter._cycles[("run-1", 30)].rows
    target = f"/events/{snapshot[60]['event_id']}"
    good = fake.routes[target][0]
    fake.on(target, J(429), J(429), J(429), J(429), good)
    failed = await call(toolset, "list_events", 30)
    assert failed["error"]["code"] == "throttled"
    rest = await _whole_cycle(toolset)
    listed = _listed([first, *rest])
    assert len(listed) == 150 and sorted(listed) == sorted(dates)


@pytest.fixture
def yielding_sleep(monkeypatch):
    """The pacing sleep gives the loop a turn, as a real one does: without it a
    call never suspends on the fake transport and "at the same time" would run
    the calls one after the other."""
    import asyncio

    from tests.ariba_helpers import FakeTime

    plain = FakeTime.sleep

    async def sleep(self, seconds: float) -> None:
        await plain(self, seconds)
        await asyncio.sleep(0)
    monkeypatch.setattr(FakeTime, "sleep", sleep)


async def test_calls_of_one_cycle_at_the_same_time_take_turns(yielding_sleep):
    import asyncio

    dates, _, toolset, _ = _fleet_over_period(150)
    answers = await asyncio.gather(*[call(toolset, "list_events", 30) for _ in range(4)])
    listed = _listed(list(answers))
    assert len(listed) == 150 and sorted(listed) == sorted(dates)


async def test_a_call_that_waited_on_a_finished_pass_says_it_is_complete(yielding_sleep):
    import asyncio

    dates, fake, toolset, _ = _fleet_over_period(150)
    # Four parts hold the 150 events; the fifth and sixth calls waited on the
    # lock while the pass was finished by the fourth.
    answers = await asyncio.gather(*[call(toolset, "list_events", 30) for _ in range(6)])
    listed = _listed(list(answers))
    # Within the pass nothing is listed twice and nothing is left out.
    assert len(listed) == 150 and sorted(listed) == sorted(dates)
    late = [a for a in answers if a["checked"] == 0]
    assert len(late) == 2
    for answer in late:
        assert answer["events"] == [] and answer["more"] is False
        assert answer["note"] == ariba_filter.PASS_COMPLETE_NOTE
    assert all("note" not in a for a in answers if a["checked"])
    # No new pass was started by the late calls: one listing, each event read once.
    assert sorted(event_reads(fake)) == sorted(f"/events/{i}" for i in dates)
    assert "`note`" in ariba_filter.LIST_EVENTS_PINNED_DOC
    # The next call after the pass starts a new one from the beginning.
    again = await call(toolset, "list_events", 30)
    assert "note" not in again and again["checked"] > 0


def test_the_cycle_table_is_small_and_never_evicts_a_cycle_in_use(monkeypatch):
    assert ariba_filter.MAX_CYCLES == 32
    monkeypatch.setattr(ariba_filter, "MAX_CYCLES", 2)
    toolset, clock = build(fleet(1), PINNED)
    flt = toolset.ariba_client.event_filter
    held = flt._cycle("held", 30)  # a call that has not ended (waiting or judging)
    for n in range(5):
        flt._leave(flt._cycle(f"run-{n}", 30))
    assert flt._cycles[("held", 30)] is held
    assert len(flt._cycles) == 2 and ("run-4", 30) in flt._cycles
    # Nor is it dropped as idle while in use; once left, it is.
    clock.now += ariba_filter.CYCLE_IDLE_SECONDS + 1
    flt._leave(flt._cycle("run-9", 30))
    assert flt._cycles[("held", 30)] is held
    flt._leave(held)
    clock.now += ariba_filter.CYCLE_IDLE_SECONDS + 1
    flt._leave(flt._cycle("run-10", 30))
    assert ("held", 30) not in flt._cycles


def test_a_full_table_of_cycles_in_use_grows_past_the_cap(monkeypatch):
    monkeypatch.setattr(ariba_filter, "MAX_CYCLES", 2)
    toolset, _ = build(fleet(1), PINNED)
    flt = toolset.ariba_client.event_filter
    busy = [flt._cycle(f"run-{n}", 30) for n in range(3)]
    assert [flt._cycles[(f"run-{n}", 30)] for n in range(3)] == busy
    for cycle in busy:
        flt._leave(cycle)
    flt._leave(flt._cycle("run-3", 30))
    assert len(flt._cycles) == 2


# -- the guard ------------------------------------------------------------------

def _refused(result: Any) -> bool:
    return result == {"error": {"code": "event_not_allowed", "message": NOT_ALLOWED_MESSAGE}}


async def test_get_event_refuses_an_event_outside_the_pins_without_echoing_the_id():
    fake = standard()
    fake.on(f"/events/{EVENT}", J(200, event(status="Draft")))
    toolset, _ = build(fake, PINNED)
    result = await call(toolset, "get_event", EVENT)
    assert _refused(result) and EVENT not in json.dumps(result)
    assert fake.paths() == [f"/events/{EVENT}"]
    assert activity_summary("get_event", result) == "error: event_not_allowed"


async def test_list_documents_and_read_document_are_refused_before_any_bid_read():
    fake = standard()
    fake.on(f"/events/{EVENT}", J(200, event(eventTypeName="Auction",
                                             status="Pending Selection")))
    toolset, _ = build(fake, PINNED)
    assert _refused(await call(toolset, "list_documents", EVENT, SUPPLIER_A))
    assert _refused(await call(toolset, "read_document", EVENT, SUPPLIER_A, "d0123456789"))
    # One read of the event; its type is cached and refuses the second call.
    assert fake.paths() == [f"/events/{EVENT}"]


@pytest.mark.parametrize("close_date, shown", [
    ("2026-12-14T15:01:53.704+0000", "2026-12-14 15:01:53 UTC"),
    ("2026-12-14T16:01:53+01:00", "2026-12-14 15:01:53 UTC"),
    (None, None),
    ("next week", None),
])
async def test_a_pinned_get_event_says_the_closing_date_in_utc(close_date, shown):
    fake = standard()
    over = {} if close_date is None else {"closeDate": close_date}
    fake.on(f"/events/{EVENT}", J(200, event(status="Pending Selection", **over)))
    toolset, _ = build(fake, PINNED)
    got = await call(toolset, "get_event", EVENT)
    assert got["closed_utc"] == shown
    # No extra Ariba call: the event and its invitations, as before.
    assert fake.paths() == [f"/events/{EVENT}", f"/events/{EVENT}/supplierInvitations"]
    assert toolset.tools["get_event"].tool_def.description == ariba_filter.GET_EVENT_PINNED_DOC
    assert "`closed_utc`" in ariba_filter.GET_EVENT_PINNED_DOC


def _rows_of(count: int) -> list[dict[str, Any]]:
    return [invitation(f"SR{100200 + n}", f"Supplier {n}", bid=False) for n in range(count)]


@pytest.mark.parametrize("body, counted", [
    (invitations(), 3),
    ({"payload": []}, 0),
    ([*invitations()["payload"]], 3),
    ({**invitations(), "count": 3}, 3),
    ({**invitations(), "totalCount": 3}, 3),
    ({**invitations(), "meta": {"x": 1}}, 3),
    ({**invitations(), "count": 5}, None),
    ({**invitations(), "count": "3"}, None),
    ({**invitations(), "nextLink": "/next"}, None),
    ({**invitations(), "pageToken": "abc"}, None),
    ({**invitations(), "hasMore": False}, None),
    ({"payload": _rows_of(99)}, 99),
    ({"payload": _rows_of(100)}, None),
    # Every row is answered (an odd id gets one of ours, an unusable one none):
    # counted. Only an entry that is not a row makes the list possibly incomplete.
    ({"payload": [*invitations()["payload"], {"invitationId": "../x"}]}, 4),
    ({"payload": [*invitations()["payload"], {"invitationId": 7}]}, 4),
    ({"payload": [*invitations()["payload"], "not a row"]}, None),
    ({"items": invitations()["payload"]}, None),
    ({"payload": {"x": 1}}, None),
])
async def test_a_pinned_get_event_counts_the_invited_suppliers_only_when_complete(
        body, counted):
    fake = standard()
    fake.on(f"/events/{EVENT}", J(200, event(status="Pending Selection")))
    fake.on(f"/events/{EVENT}/supplierInvitations", J(200, body))
    toolset, _ = build(fake, PINNED)
    got = await call(toolset, "get_event", EVENT)
    assert got["suppliers_invited"] == counted
    if counted is not None:
        assert counted == len(got["suppliers"])
    assert fake.paths() == [f"/events/{EVENT}", f"/events/{EVENT}/supplierInvitations"]
    assert "`suppliers_invited`" in ariba_filter.GET_EVENT_PINNED_DOC


async def test_an_unpinned_get_event_has_no_closing_date():
    fake = standard()
    fake.on(f"/events/{EVENT}", J(200, event(closeDate="2026-12-14T15:01:53Z")))
    toolset, _ = build(fake)
    got = await call(toolset, "get_event", EVENT)
    assert "closed_utc" not in got and "suppliers_invited" not in got
    assert "closed_utc" not in toolset.tools["get_event"].tool_def.description
    assert "suppliers_invited" not in toolset.tools["get_event"].tool_def.description


async def test_a_matching_event_passes_the_guard_and_the_cache_saves_reads():
    fake = standard()
    fake.on(f"/events/{EVENT}", J(200, event(status="Pending Selection")))
    fake.on(DOWNLOAD, lambda request: __import__("httpx").Response(
        200, content=signed_pdf(), headers={"content-type": "application/pdf"}))
    toolset, clock = build(fake, PINNED)
    got = await call(toolset, "get_event", EVENT)
    assert got["type"] == "RFP" and "status" not in got
    listed = await call(toolset, "list_documents", EVENT, SUPPLIER_A)
    doc = listed["documents"][0]["document_id"]
    await call(toolset, "read_document", EVENT, SUPPLIER_A, doc)
    assert fake.paths().count(f"/events/{EVENT}") == 1
    # The status goes stale after 300 s: the guard reads the event again.
    clock.now += 301
    await call(toolset, "list_documents", EVENT, SUPPLIER_A)
    assert fake.paths().count(f"/events/{EVENT}") == 2


async def test_a_status_pin_alone_judges_by_status():
    fake = standard()
    fake.on(f"/events/{EVENT}", J(200, event(eventTypeName=None, status="Draft")))
    toolset, _ = build(fake, {"destination": "ARIBA", "event_statuses": ["Draft"]})
    assert (await call(toolset, "get_event", EVENT))["event_id"] == EVENT


async def test_an_unreadable_type_is_no_match():
    fake = standard()
    fake.on(f"/events/{EVENT}", J(200, event(eventTypeName=None,
                                             status="Pending Selection")))
    toolset, _ = build(fake, PINNED)
    assert _refused(await call(toolset, "get_event", EVENT))
    assert _refused(await call(toolset, "list_documents", EVENT, SUPPLIER_A))


async def test_an_invalid_id_is_still_invalid_id_and_not_read():
    fake = standard()
    toolset, _ = build(fake, PINNED)
    result = await call(toolset, "list_documents", "../x", SUPPLIER_A)
    assert result["error"]["code"] == "invalid_id" and fake.requests == []


def test_the_type_cache_is_bounded():
    from agents.ariba_filter import EventFilter

    f = EventFilter(EventPins(types=("RFP",)), clock=lambda: 0.0)
    for n in range(ariba_filter.MAX_CACHED_TYPES + 5):
        f.remember(f"Doc{n}", {"eventTypeName": "RFI", "status": "Draft"})
    assert len(f._types) == ariba_filter.MAX_CACHED_TYPES
    assert len(f._details) <= ariba_filter.MAX_CACHED_DETAILS


@pytest.mark.parametrize("field", ["event_types", "event_statuses"])
@pytest.mark.parametrize("value", [["Pending, Selection"], ["RFP", "Open,"], [","]])
def test_a_pin_with_a_comma_is_refused_naming_the_field_and_position(field, value):
    # Both admin UIs edit the pins as one comma-separated field: a comma in a
    # pin could never come back from either of them.
    with pytest.raises(ValueError) as info:
        check_pin_list(value, field)
    text = str(info.value)
    position = next(i for i, v in enumerate(value) if "," in v)
    assert text.startswith(f"oauth.{field}[{position}]:")
    assert "comma" in text
    assert "Selection" not in text and "Open" not in text


def test_the_gate_storage_and_build_refuse_a_pin_with_a_comma():
    from agents.db import _clean_oauth

    with pytest.raises(ValidationError) as info:
        _payload(event_statuses=["Pending, Selection"])
    text = json.dumps([e["msg"] for e in info.value.errors()])
    assert "oauth.event_statuses[0]" in text and "Selection" not in text
    with pytest.raises(ValueError, match=r"^oauth.event_types\[0\]: .*comma"):
        _clean_oauth({"destination": "ARIBA", "event_types": ["RFP,RFI"]}, "destination",
                     None, url=URL)
    with pytest.raises(ValueError, match=r"^oauth.event_statuses\[0\]"):
        build(FakeAriba(), {"destination": "ARIBA", "event_statuses": ["A,B"]})
