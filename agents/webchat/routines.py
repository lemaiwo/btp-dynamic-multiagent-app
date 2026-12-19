"""Web chat routines: the schedule maths, the request model and the switch.

A routine is a prompt a chat user scheduled to run by itself, daily or
weekly at one time of day. Times are UTC on the server: the page converts
from and to the browser's zone, so a routine shifts by an hour when daylight
saving changes (a decision of the design, not an oversight).

Standard library and pydantic only, no FastAPI and no database: the storage
(``routine_store.py``), the routes (``routine_routes.py``) and the scheduler
all read the same rules from here.

The request model refuses rather than repairs: a prompt with a control
character other than line feed and tab is refused (not stripped; only a
carriage return is first made a line feed, as a pasted CRLF text), a time is
exactly ``HH:MM`` in ASCII digits, ``weekday`` belongs to a weekly routine
only. Every refusal is a fixed text naming the field and the rule, never the
value (the app's 422 handler drops the input).
"""

from __future__ import annotations

import os
import re
import unicodedata
from datetime import datetime, time, timedelta, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agents.webchat.my_models import Name

DAILY = "daily"
WEEKLY = "weekly"
KINDS = (DAILY, WEEKLY)
MAX_ROUTINES = 5
PROMPT_MAX = 4000
MINUTES_PER_DAY = 24 * 60
SWITCH_ENV = "CHAT_ROUTINES"

# ASCII digits only: ``\d`` would take any Unicode digit.
_TIME_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_PROMPT_KEEP = frozenset("\n\t")


def routines_enabled() -> bool:
    """Whether routines are on: off only for ``CHAT_ROUTINES`` exactly ``0``.
    Read at every call, so a test (or a restaged app) sees the change."""
    return os.environ.get(SWITCH_ENV) != "0"


def _check_schedule(kind: str, weekday: int | None, minute_of_day: int) -> None:
    if kind not in KINDS:
        raise ValueError("kind: must be daily or weekly")
    if isinstance(minute_of_day, bool) or not isinstance(minute_of_day, int) \
            or not 0 <= minute_of_day < MINUTES_PER_DAY:
        raise ValueError("minute_of_day: must be 0 to 1439")
    if kind == WEEKLY:
        if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 6:
            raise ValueError("weekday: must be 0 to 6 for a weekly routine")
    elif weekday is not None:
        raise ValueError("weekday: only for a weekly routine")


def next_occurrence(kind: str, weekday: int | None, minute_of_day: int,
                    after: datetime) -> datetime:
    """The first run time strictly after ``after``, as aware UTC.

    ``after`` naive counts as UTC. A routine due while the app was down is
    run once and then moved to the next slot after "now", never once per
    missed slot: the scheduler passes the time it claims at.
    """
    _check_schedule(kind, weekday, minute_of_day)
    if after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    after = after.astimezone(timezone.utc)
    at = time(minute_of_day // 60, minute_of_day % 60, tzinfo=timezone.utc)
    if kind == DAILY:
        candidate = datetime.combine(after.date(), at)
        step = timedelta(days=1)
    else:
        days = (int(weekday) - after.weekday()) % 7  # type: ignore[arg-type]
        candidate = datetime.combine(after.date() + timedelta(days=days), at)
        step = timedelta(days=7)
    if candidate <= after:
        candidate += step
    return candidate


def time_text(minute_of_day: int) -> str:
    """``HH:MM`` of a stored ``minute_of_day``."""
    return f"{minute_of_day // 60:02d}:{minute_of_day % 60:02d}"


class ScheduleIn(BaseModel):
    """``{kind, time: "HH:MM", weekday?}``; ``weekday`` 0 = Monday .. 6."""

    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["daily", "weekly"]
    time: str = Field(max_length=5)
    weekday: Annotated[int, Field(ge=0, le=6)] | None = None

    @field_validator("time")
    @classmethod
    def _hh_mm(cls, value: str) -> str:
        if _TIME_RE.fullmatch(value) is None:
            raise ValueError("schedule.time: must be HH:MM from 00:00 to 23:59")
        return value

    @model_validator(mode="after")
    def _weekday_for_weekly_only(self) -> ScheduleIn:
        if self.kind == WEEKLY and self.weekday is None:
            raise ValueError("schedule.weekday: required for a weekly routine")
        if self.kind == DAILY and self.weekday is not None:
            raise ValueError("schedule.weekday: only for a weekly routine")
        return self

    @property
    def minute_of_day(self) -> int:
        hours, minutes = self.time.split(":")
        return int(hours) * 60 + int(minutes)


class RoutineIn(BaseModel):
    """A routine as created or replaced (``PUT`` is a whole replace): every
    key is required, ``agent_ref`` may be ``null`` (the orchestrator).
    Whether the caller may use ``agent_ref`` is the route's check."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: Name
    agent_ref: Annotated[str, Field(min_length=1, max_length=80)] | None
    prompt: Annotated[str, Field(min_length=1, max_length=PROMPT_MAX)]
    schedule: ScheduleIn
    enabled: bool

    @field_validator("prompt", mode="before")
    @classmethod
    def _line_feeds(cls, value: Any) -> Any:
        # A CRLF or a lone CR (a pasted Windows text) becomes a line feed
        # before the length and character checks: the stored prompt holds
        # line feeds only. A non-string is left for the strict type check.
        if isinstance(value, str):
            return value.replace("\r\n", "\n").replace("\r", "\n")
        return value

    @field_validator("prompt")
    @classmethod
    def _plain_prompt(cls, value: str) -> str:
        for ch in value:
            if ch not in _PROMPT_KEEP and unicodedata.category(ch) in ("Cc", "Cs"):
                raise ValueError("prompt: control characters other than line feed "
                                 "and tab are not allowed")
        if not value.strip():
            raise ValueError("prompt: must not be empty")
        return value


def schedule_columns(schedule: ScheduleIn) -> dict[str, Any]:
    """The stored columns of a schedule: ``kind``, ``weekday``, ``minute_of_day``."""
    return {"kind": schedule.kind, "weekday": schedule.weekday,
            "minute_of_day": schedule.minute_of_day}
