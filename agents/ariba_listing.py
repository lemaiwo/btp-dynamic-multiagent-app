"""The event listing of ``builtin:ariba`` and the review key of an event.

**The listing** (:func:`list_window`, :func:`read_period`), complete only for
a pinned entry: without pins ``list_events`` stays the one read of at most 100
events it always was.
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
its code (``AribaClient.fetch``). Nothing is cached here: the pinned listing
keeps its snapshot per agent run (``agents/ariba_filter.py``).

**The review key** (:func:`review_key`): ``<event id>@YYYYMMDDTHHMMSSZ``, the
closing date in UTC to the second, or ``<event id>@none`` when the event has
none that can be read. A workflow takes it as its item id: the same closing
date is the same item, a new one is a new item.

Standard library only at import; the helpers of ``agents.ariba_tools`` are
imported inside the functions that need them (that module imports this one).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

MAX_LISTED_EVENTS = 1_000
MAX_IDENTIFIER_PAGES = 32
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


def _close_second(close_date: Any) -> datetime | None:
    """The closing date in UTC cut to the second: the one reading behind both
    :func:`review_key` and :func:`closed_utc`, so they never name different
    moments. A date without a zone is read as UTC."""
    moment = _moment(close_date, naive_is_utc=True)
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).replace(microsecond=0)


def closed_utc(close_date: Any) -> str | None:
    """``YYYY-MM-DD HH:MM:SS UTC`` (the second of :func:`review_key`), or
    ``None`` when the date is absent or cannot be read; never Ariba's text."""
    moment = _close_second(close_date)
    return None if moment is None else moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def review_key(event_id: str, close_date: Any) -> str:
    """``<event id>@YYYYMMDDTHHMMSSZ`` (the closing date in UTC), or
    ``<event id>@none`` when it is absent or cannot be read. A date without a
    zone is read as UTC: the key only has to change when the date does. The
    date counts to the second (fractions are dropped), so two closing dates
    within the same second give the same key. ``ValueError`` for an id that
    would put another character in the key."""
    moment = _close_second(close_date)
    stamp = "none" if moment is None else moment.strftime("%Y%m%dT%H%M%SZ")
    key = f"{event_id}@{stamp}"
    if not isinstance(event_id, str) or "@" in event_id or not _REVIEW_KEY_RE.fullmatch(key):
        raise ValueError("an event id of letters, digits, '_', '.' and '-'")
    return key


# A key of the invitations answer that may say "there is more" (paging).
_PAGING_KEY_RE = re.compile(r"next|page|skip|token|more|link|cursor|count|total", re.I)
_COUNT_KEY_RE = re.compile(r"(total)?_?count|total", re.I)


def invited_count(body: Any, kept: int) -> int | None:
    """The number of invited suppliers when the invitations answer shows it
    holds the whole list, else ``None`` (never a number that looks complete).

    ``GET /events/{id}/supplierInvitations`` is read as one page and its paging,
    if any, is not known. Complete only when: the rows are a list, bare or under
    ``payload``; every entry is a row of the answer (``kept``: every object is
    answered, an id that cannot be used included, see agents/ariba_suppliers.py;
    an entry that is not an object is not, so the number would not be Ariba's);
    fewer than
    ``MAX_EVENTS`` (100) rows, the largest page Ariba answers elsewhere; and no
    top-level key that may page (a next link, page, token, skip, cursor or
    "more" key), except a count or total that is an integer equal to the rows."""
    from agents.ariba_tools import MAX_EVENTS

    extra: dict[str, Any] = {}
    if isinstance(body, dict):
        raw = body.get("payload")
        extra = {k: v for k, v in body.items() if k != "payload"}
    else:
        raw = body
    if not isinstance(raw, list) or len(raw) != kept or len(raw) >= MAX_EVENTS:
        return None
    for key, value in extra.items():
        if not _PAGING_KEY_RE.search(str(key)):
            continue
        if not (_COUNT_KEY_RE.fullmatch(str(key)) and type(value) is int and value == kept):
            return None
    return kept


def _honoured(rows: list[dict[str, Any]], lo: int, hi: int) -> bool:
    """Whether every row with a readable date lies in the window asked for
    (bounds included: a millisecond of rounding is not a refusal)."""
    for row in rows:
        moment = epoch_ms(row.get("createDate"))
        if moment is not None and not lo <= moment <= hi:
            return False
    return True


async def read_period(client: Any, lo: int, hi: int, *,
                      max_pages: int = MAX_IDENTIFIER_PAGES
                      ) -> tuple[list[dict[str, Any]], bool, int]:
    """The events created in ``(lo, hi)`` (epoch ms, exclusive), whether some
    may be missing, and the number of reads (see the module docstring)."""
    from agents.ariba_tools import MAX_EVENTS, _payload, _rows, _timestamp, is_id

    pending = [(lo, hi)]
    seen: dict[str, dict[str, Any]] = {}
    more = False
    pages = 0
    while pending:
        if pages >= max_pages or len(seen) >= MAX_LISTED_EVENTS:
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


async def list_window(client: Any, window: int, *, complete: bool = False
                      ) -> tuple[list[dict[str, Any]], bool]:
    """The events created in the last ``window`` days (checked by the caller)
    and whether some may be missing. ``complete`` halves full pages (the
    pinned listing); without it this is the one read it always was: at most
    ``MAX_EVENTS`` events, ``more`` when the page was full. ``client`` gives
    ``get_json`` and ``_wall`` (epoch seconds, read once)."""
    now = int(client._wall() * 1000)
    events, more, _ = await read_period(client, now - window * DAY_MS, now,
                                        max_pages=MAX_IDENTIFIER_PAGES if complete else 1)
    return events, more
