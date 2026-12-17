"""The event listing of ``builtin:ariba`` and the review key of an event.

**The listing** (:class:`EventListing`, :func:`read_period`).
``GET /events/identifiers`` filters on the creation date only
(``createDateFrom gt <ms> and createDateTo lt <ms>``), answers at most
``MAX_EVENTS`` (100) rows and has no paging that is known. So a full page
halves its period and asks for both halves, the newer one first; the halves
overlap by one millisecond (the filter is ``gt`` / ``lt``, and an event on
the boundary must not fall between them), and the merge drops an event seen
before. It stops at ``MAX_LISTED_EVENTS`` events or ``MAX_IDENTIFIER_PAGES``
reads; a full page whose window holds one millisecond cannot be split and is
taken as it is. ``more`` is true only when something may be left: a stop, a
millisecond that holds more than a page, or a server that does not honour the
filter (a row dated outside the window it was asked for: the split would
never end, so it ends there). One listing reads the wall clock once: every
read of it has the same "now". A refusal of any read ends the listing with
its code (``AribaClient.fetch``). A listing of a single page is exactly the one
request and answer it was before; a listing of several pages is kept for
``LISTING_CACHE_SECONDS`` per ``days`` (the period is listed again on every
``list_events`` call, and a pinned listing is judged 40 events per call), so a
new event shows up when that ends.

**The review key** (:func:`review_key`): ``<event id>@YYYYMMDDTHHMMSSZ``, the
closing date in UTC to the second, or ``<event id>@none`` when the event has
none that can be read. A workflow takes it as its item id: the same closing
date is the same item, a new one is a new item.

Standard library only at import; the helpers of ``agents.ariba_tools`` are
imported inside the functions that need them (that module imports this one).
"""

from __future__ import annotations

import re
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any

MAX_LISTED_EVENTS = 1_000
MAX_IDENTIFIER_PAGES = 32
LISTING_CACHE_SECONDS = 120.0
MAX_CACHED_LISTINGS = 8
DAY_MS = 86_400_000

_REVIEW_KEY_RE = re.compile(r"[A-Za-z0-9_.@-]{1,96}")
_ISO_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?"
    r"(Z|[+-]\d{2}:?\d{2})?")


def _moment(value: Any, *, naive_is_utc: bool) -> datetime | None:
    """An Ariba date as an aware datetime: epoch milliseconds or ISO 8601 with
    ``Z``, ``+HH:MM`` or ``+HHMM``; ``None`` for anything else."""
    if type(value) is int:
        if not 0 <= value < 10**14:
            return None
        return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value)
    if not isinstance(value, str):
        return None
    match = _ISO_RE.fullmatch(value)
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    if zone is None:
        if not naive_is_utc:
            return None
        tz = timezone.utc
    elif zone == "Z":
        tz = timezone.utc
    else:
        digits = zone[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        if offset >= timedelta(hours=24):
            return None
        tz = timezone(-offset if zone[0] == "-" else offset)
    try:
        return datetime(int(year), int(month), int(day), int(hour), int(minute),
                        int(second or 0), int((fraction or "0")[:6].ljust(6, "0")),
                        tzinfo=tz)
    except ValueError:
        return None


def epoch_ms(value: Any) -> int | None:
    """An Ariba date with a known zone as epoch milliseconds, else ``None``."""
    moment = _moment(value, naive_is_utc=False)
    if moment is None:
        return None
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (moment - epoch) // timedelta(milliseconds=1)


def review_key(event_id: str, close_date: Any) -> str:
    """``<event id>@YYYYMMDDTHHMMSSZ`` (the closing date in UTC), or
    ``<event id>@none`` when it is absent or cannot be read. A date without a
    zone is read as UTC: the key only has to change when the date does.
    ``ValueError`` for an id that would put another character in the key."""
    moment = _moment(close_date, naive_is_utc=True)
    stamp = "none" if moment is None else moment.astimezone(timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ")
    key = f"{event_id}@{stamp}"
    if not isinstance(event_id, str) or "@" in event_id or not _REVIEW_KEY_RE.fullmatch(key):
        raise ValueError("an event id of letters, digits, '_', '.' and '-'")
    return key


def _honoured(rows: list[dict[str, Any]], lo: int, hi: int) -> bool:
    """Whether every row with a readable date lies in the window asked for
    (bounds included: a millisecond of rounding is not a refusal)."""
    for row in rows:
        moment = epoch_ms(row.get("createDate"))
        if moment is not None and not lo <= moment <= hi:
            return False
    return True


async def read_period(client: Any, lo: int, hi: int
                      ) -> tuple[list[dict[str, Any]], bool, int]:
    """The events created in ``(lo, hi)`` (epoch ms, exclusive), whether some
    may be missing, and the number of reads (see the module docstring)."""
    from agents.ariba_tools import MAX_EVENTS, _payload, _rows, _timestamp, is_id

    pending = [(lo, hi)]
    seen: dict[str, dict[str, Any]] = {}
    more = False
    pages = 0
    while pending:
        if pages >= MAX_IDENTIFIER_PAGES or len(seen) >= MAX_LISTED_EVENTS:
            more = True
            break
        low, high = pending.pop()
        body = await client.get_json("/events/identifiers", params={
            "$filter": f"(createDateFrom gt {low} and createDateTo lt {high})",
            "$top": str(MAX_EVENTS),
        }, step="events")
        pages += 1
        rows = _rows(_payload(body))
        for row in rows[:MAX_EVENTS]:
            event_id = row.get("internalId")
            if is_id(event_id) and event_id not in seen:
                project = row.get("parentProjectId")
                seen[event_id] = {"event_id": event_id,
                                  "project_id": project if is_id(project) else None,
                                  "created": _timestamp(row.get("createDate"))}
        if len(rows) < MAX_EVENTS:
            continue
        if not _honoured(rows, low, high):
            more = True
            break
        if high - low <= 2:
            # One millisecond holds a full page: nothing narrower to ask for.
            more = True
            continue
        mid = (low + high) // 2
        # Each half strictly narrower than its window, overlapping by 1 ms.
        pending.append((low, min(mid + 1, high - 1)))
        pending.append((max(mid - 1, low + 1), high))  # the newer half, asked first
    events = list(seen.values())
    if len(events) > MAX_LISTED_EVENTS:
        events, more = events[:MAX_LISTED_EVENTS], True
    return events, more, pages


class EventListing:
    """The listing of one toolset's client, with its short cache.

    ``client`` gives ``get_json``, ``_wall`` (epoch seconds) and ``_clock``
    (monotonic seconds)."""

    def __init__(self, client: Any) -> None:
        self._client = client
        # days -> (monotonic time read, events, more); listings of several pages
        self._kept: OrderedDict[int, tuple[float, list[dict[str, Any]], bool]] = OrderedDict()

    async def identifiers(self, window: int) -> tuple[list[dict[str, Any]], bool]:
        """The events created in the last ``window`` days (checked by the
        caller) and whether some may be missing."""
        kept = self._kept.get(window)
        if kept is not None and self._client._clock() - kept[0] < LISTING_CACHE_SECONDS:
            return [dict(event) for event in kept[1]], kept[2]
        self._kept.pop(window, None)
        now = int(self._client._wall() * 1000)
        events, more, pages = await read_period(self._client, now - window * DAY_MS, now)
        if pages > 1:
            self._kept[window] = (self._client._clock(), [dict(e) for e in events], more)
            while len(self._kept) > MAX_CACHED_LISTINGS:
                self._kept.popitem(last=False)
        return events, more
