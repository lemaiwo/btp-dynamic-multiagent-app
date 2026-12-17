"""The complete event listing of ``builtin:ariba`` (``agents/ariba_listing.py``).

``/events/identifiers`` answers at most 100 rows and has no known paging: a
full page halves the period (the halves overlap by 1 ms, the filter being
``gt`` / ``lt``) up to ``MAX_LISTED_EVENTS``: the listing of a pinned entry
(without pins ``list_events`` stays one read). And the review key of an event.
Synthetic data only: a fake Ariba that honours the date filter.
"""

from __future__ import annotations

import os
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

from agents import ariba_listing  # noqa: E402
from agents.ariba_listing import (  # noqa: E402
    MAX_IDENTIFIER_PAGES,
    MAX_LISTED_EVENTS,
    closed_utc,
    review_key,
)
from agents.ariba_tools import AribaError, ariba_toolset  # noqa: E402
from tests.ariba_helpers import FakeAriba, FakeResolver, FakeTime, J  # noqa: E402

NOW_MS = 1_790_000_100_000
DAY_MS = 86_400_000
SINCE = NOW_MS - 30 * DAY_MS
_FILTER = re.compile(r"\(createDateFrom gt (-?\d+) and createDateTo lt (-?\d+)\)")


def eid(n: int) -> str:
    return f"Doc{200300400 + n}"


class Period:
    """``/events/identifiers`` that honours the date filter: the newest
    ``$top`` events with ``lo < createDate < hi``."""

    def __init__(self, dates: dict[str, int]) -> None:
        self.dates = dict(dates)
        self.windows: list[tuple[int, int]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        match = _FILTER.fullmatch(request.url.params["$filter"])
        assert match, request.url.params["$filter"]
        lo, hi = int(match.group(1)), int(match.group(2))
        self.windows.append((lo, hi))
        inside = sorted(((d, i) for i, d in self.dates.items() if lo < d < hi), reverse=True)
        top = int(request.url.params["$top"])
        rows = [{"internalId": i, "parentProjectId": "WS1", "createDate": d}
                for d, i in inside[:top]]
        return httpx.Response(200, json={"payload": rows})


def spread(count: int, lo: int = SINCE + 1, hi: int = NOW_MS - 1) -> dict[str, int]:
    step = (hi - lo) // max(count, 1)
    return {eid(n): lo + n * step for n in range(count)}


def build(period: Period, wall=None):
    fake = FakeAriba().on("/events/identifiers", period)
    clock = FakeTime()
    toolset = ariba_toolset(
        {"destination": "ARIBA"}, auth_mode="destination", resolver=FakeResolver(),
        transport=fake.transport(), sleep=clock.sleep, clock=clock.clock,
        wall=wall or (lambda: NOW_MS / 1000))
    return toolset, fake, clock


async def listing(toolset, days: int = 30) -> dict[str, Any]:
    """The complete listing a pinned entry uses."""
    events, more = await toolset.ariba_client.identifiers(days, complete=True)
    return {"events": events, "more": more}


def ids(answer: dict[str, Any]) -> list[str]:
    return [e["event_id"] for e in answer["events"]]


# -- the listing ------------------------------------------------------------------

async def test_one_page_is_one_request_as_before():
    period = Period(spread(30))
    toolset, fake, _ = build(period)
    answer = await listing(toolset)
    assert len(answer["events"]) == 30 and answer["more"] is False
    assert period.windows == [(SINCE, NOW_MS)]


async def test_a_full_page_is_split_and_merged_without_duplicates():
    period = Period(spread(150))
    toolset, _, _ = build(period)
    answer = await listing(toolset)
    assert sorted(ids(answer)) == sorted(period.dates) and len(ids(answer)) == 150
    assert answer["more"] is False
    # The root and its two halves; the halves overlap by one millisecond each way.
    (lo, hi), *halves = period.windows
    mid = (lo + hi) // 2
    assert sorted(halves) == [(lo, mid + 1), (mid - 1, hi)]
    # The newer half is asked first.
    assert halves[0] == (mid - 1, hi)


async def test_an_event_on_the_split_boundary_is_not_lost():
    mid = (SINCE + NOW_MS) // 2
    dates = spread(110, mid + 10, NOW_MS - 1)
    dates.update({"DocAtMid": mid, "DocBefore": mid - 1, "DocAfter": mid + 1})
    period = Period(dates)
    toolset, _, _ = build(period)
    answer = await listing(toolset)
    assert {"DocAtMid", "DocBefore", "DocAfter"} <= set(ids(answer))
    assert len(ids(answer)) == len(set(ids(answer))) == 113


async def test_the_listing_stops_at_1000_events_and_says_more():
    period = Period(spread(1_500))
    toolset, _, _ = build(period)
    answer = await listing(toolset)
    assert len(ids(answer)) == MAX_LISTED_EVENTS == 1_000
    assert len(set(ids(answer))) == 1_000 and answer["more"] is True
    assert len(period.windows) <= MAX_IDENTIFIER_PAGES
    # Newest first: the newest events are the ones listed.
    newest = sorted(period.dates, key=period.dates.get, reverse=True)[:900]
    assert set(newest) <= set(ids(answer))


async def test_a_full_page_of_one_millisecond_does_not_loop():
    period = Period({eid(n): NOW_MS - 5_000 for n in range(150)})
    toolset, _, _ = build(period)
    answer = await listing(toolset)
    assert len(ids(answer)) == 100 and answer["more"] is True
    assert len(period.windows) <= MAX_IDENTIFIER_PAGES
    assert all(hi > lo for lo, hi in period.windows)


async def test_a_one_millisecond_window_is_not_split():
    # A full page whose window holds a single millisecond: accepted as it is.
    events, more, pages = await ariba_listing.read_period(
        _Client(Period({eid(n): 11 for n in range(120)})), 10, 12)
    assert len(events) == 100 and more is True and pages == 1


async def test_a_server_that_ignores_the_filter_ends_the_split():
    rows = [{"internalId": eid(n), "createDate": NOW_MS - 1_000 + n} for n in range(100)]
    fake = FakeAriba().on("/events/identifiers", J(200, {"payload": rows}))
    clock = FakeTime()
    toolset = ariba_toolset(
        {"destination": "ARIBA"}, auth_mode="destination", resolver=FakeResolver(),
        transport=fake.transport(), sleep=clock.sleep, clock=clock.clock,
        wall=lambda: NOW_MS / 1000)
    answer = await listing(toolset)
    assert len(ids(answer)) == 100 and answer["more"] is True
    assert len(fake.requests) < MAX_IDENTIFIER_PAGES


async def test_one_listing_has_one_now_for_all_its_reads():
    ticks = iter(range(10_000))
    period = Period(spread(250))
    toolset, _, _ = build(period, wall=lambda: (NOW_MS + 60_000 * next(ticks)) / 1000)
    await listing(toolset)
    assert len(period.windows) > 1
    assert max(hi for _, hi in period.windows) == NOW_MS
    assert min(lo for lo, _ in period.windows) == SINCE


async def test_without_pins_list_events_stays_one_read_of_at_most_100():
    period = Period(spread(150))
    toolset, _, _ = build(period)
    answer = await toolset.tools["list_events"].function(SimpleNamespace(run_id="r"), 30)
    assert len(answer["events"]) == 100 and answer["more"] is True
    assert period.windows == [(SINCE, NOW_MS)]


async def test_a_refusal_of_a_later_page_ends_the_listing_with_its_code():
    period = Period(spread(150))
    answers = [period, lambda request: httpx.Response(429)]
    fake = FakeAriba().on("/events/identifiers", *answers)
    clock = FakeTime()
    toolset = ariba_toolset(
        {"destination": "ARIBA"}, auth_mode="destination", resolver=FakeResolver(),
        transport=fake.transport(), sleep=clock.sleep, clock=clock.clock,
        wall=lambda: NOW_MS / 1000)
    with pytest.raises(AribaError) as info:
        await listing(toolset)
    assert info.value.code == "throttled"


class _Client:
    """The two members of the client a listing uses."""

    def __init__(self, period: Period) -> None:
        self.period = period

    async def get_json(self, path: str, *, params: dict[str, str], step: str) -> Any:
        request = httpx.Request("GET", "https://x.test" + path, params=params)
        return self.period(request).json()


# -- the review key ---------------------------------------------------------------

@pytest.mark.parametrize("close_date", [
    "2026-12-14T15:01:53.704+0000",
    "2026-12-14T15:01:53Z",
    "2026-12-14T15:01:53.1Z",
    "2026-12-14T16:01:53.704+01:00",
    "2026-12-14T10:01:53-0500",
    1_797_260_513_704,
])
def test_the_review_key_is_the_close_date_in_utc(close_date):
    assert review_key("Doc123", close_date) == "Doc123@20261214T150153Z"


@pytest.mark.parametrize("close_date", [
    None, "", "soon", "2026-13-14T15:01:53Z", True, 1.5, -1, {"x": 1}, [],
])
def test_the_review_key_without_a_readable_close_date(close_date):
    assert review_key("Doc123", close_date) == "Doc123@none"


@pytest.mark.parametrize("close_date", [
    "2026-12-14T15:01:53.999+0000", "2026-12-14T23:59:59.5-0500", "2026-12-14T15:01:53",
    1_797_260_513_704, None, "soon",
])
def test_closed_utc_and_the_review_key_name_the_same_second(close_date):
    shown = closed_utc(close_date)
    key = review_key("Doc1", close_date)
    if shown is None:
        assert key == "Doc1@none"
    else:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC", shown)
        assert key == "Doc1@" + shown[:-4].replace("-", "").replace(":", "").replace(
            " ", "T") + "Z"


def test_a_review_key_holds_only_safe_characters():
    for close in ("2026-12-14T15:01:53Z", None):
        assert re.fullmatch(r"[A-Za-z0-9_.@-]+", review_key("Doc_1.2-3", close))
    with pytest.raises(ValueError):
        review_key("Doc 1", None)
