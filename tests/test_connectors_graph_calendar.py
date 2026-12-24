"""The connector type ``outlook_calendar`` (``agents/connectors/graph_calendar.py``),
on an ``httpx.MockTransport`` that stands in for Microsoft Graph (the fake of
``tests/test_connectors_graph_mail.py``).

Run:  .venv/Scripts/python -m pytest tests/test_connectors_graph_calendar.py -q
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.auth import current_principal  # noqa: E402
from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import calendar_contract as cc  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import graph_calendar as gc  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.connectors import mail_contract as mc  # noqa: E402
from agents.connectors import signin  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import (  # noqa: E402
    ChatConfirmation,
    McpOAuthToken,
    SessionLocal,
    get_user_token,
    upsert_user_token,
)
from tests import connectors_confirm_helpers as h  # noqa: E402
from tests.test_connectors_graph_mail import FAILURES, FakeGraph  # noqa: E402

ALICE = h.ALICE
KIND = ctypes.TYPES["outlook_calendar"]
SUBJECT = "Board review marker-subj-6612"
DESCRIPTION = "Agenda marker-body-1907"
ETAG = 'W/"DwAAABYAAAA1"'


def event(eid: str = "AAMk-ev1=", **extra: Any) -> dict[str, Any]:
    data = {
        "id": eid, "@odata.etag": ETAG, "subject": SUBJECT,
        "start": {"dateTime": "2026-12-28T09:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": "2026-12-28T10:00:00.0000000", "timeZone": "UTC"},
        "location": {"displayName": "Room 4"},
        "organizer": {"emailAddress": {"name": "Alice", "address": "alice@example.com"}},
        "isOnlineMeeting": True, "showAs": "busy", "isCancelled": False, "isOrganizer": True,
        "attendees": [
            {"emailAddress": {"name": "Bob", "address": "bob@example.com"}, "type": "required",
             "status": {"response": "accepted"}},
            {"emailAddress": {"name": "Dan", "address": "dan@example.org"}, "type": "optional",
             "status": {"response": "none"}}],
        "body": {"contentType": "text", "content": DESCRIPTION},
    }
    data.update(extra)
    return data


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))

    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(gh, "sleep", no_sleep)
    fake.waits = waits  # type: ignore[attr-defined]
    return fake


@pytest.fixture(autouse=True)
async def _clean():
    await h.fresh_db()
    async with SessionLocal() as s:
        await s.execute(delete(McpOAuthToken))
        await s.commit()
    token = current_principal.set(ALICE)
    yield
    current_principal.reset(token)
    await cf.drain(5)
    await h.wipe()


def calendar_entry(slug: str = "work_cal", **config: Any) -> dict[str, Any]:
    cfg = {"tenant": h.TENANT, "client_id": h.CLIENT, "allow_write": True}
    cfg.update(config)
    return {"slug": slug, "type": "outlook_calendar", "name": "Work calendar",
            "description": "", "enabled": True, "audience": "everyone", "config": cfg,
            "secret": {"client_secret": h.SECRET}}


async def setup(*, signed_in: bool = True, slug: str = "work_cal",
                **config: Any) -> dict[str, Any]:
    row = await h.make_connector(calendar_entry(slug, **config))
    await h.enable_for(ALICE, row.id)
    key = KIND.sign_in_key(json.loads(row.config_json))
    if signed_in:
        async with SessionLocal() as s:
            await upsert_user_token(
                s, user_id=ALICE, server_key=key, access_token="token-alice",
                refresh_token=None, token_type="Bearer", scope=None,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
            await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == key)
                            .values(account_label="alice@example.com"))
            await s.commit()
    cid = await h.make_conversation(ALICE)
    mid = await h.make_message(cid)
    return {"row": row, "key": key, "cid": cid, "mid": mid,
            "config": KIND.check_config(json.loads(row.config_json))}


def turn_context(env: dict[str, Any], cards: list | None = None) -> ct.TurnContext:
    row = env["row"]
    return ct.TurnContext(
        connector_id=row.id, slug=row.slug, name=row.name, type=row.type, kind="personal",
        status="connected", config=env["config"], principal=ALICE, owner=ALICE,
        sign_in_key=env["key"], conversation_id=env["cid"], access="basic",
        propose=cf.ProposeContext(principal=ALICE, conversation_id=env["cid"],
                                  message_id=env["mid"],
                                  emit=(cards.append if cards is not None else lambda _c: None)))


def tools_for(env: dict[str, Any], cards: list | None = None) -> gc.CalendarTools:
    ctx = turn_context(env, cards)
    client = gh.GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    ctx.on_close(client.aclose)
    return gc.CalendarTools(client, ctx)


def execute_context(env: dict[str, Any], **config: Any) -> cf.ExecuteContext:
    row = env["row"]
    return cf.ExecuteContext(principal=ALICE, conversation_id=env["cid"],
                             confirmation_id="c-1", connector_id=row.id, slug=row.slug,
                             type=row.type, config={**env["config"], **config}, owner=ALICE,
                             sign_in_key=env["key"])


def code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


async def stored_args() -> list[dict[str, Any]]:
    async with SessionLocal() as s:
        rows = (await s.execute(select(ChatConfirmation))).scalars()
        return [json.loads(r.args_json)["args"] for r in rows]


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
async def test_write_tools_exist_only_with_allow_write(graph):
    env = await setup(allow_write=False)
    assert set(gc.build_toolset(turn_context(env)).tools) == set(cc.READ_TOOLS)
    env2 = await setup(slug="other_cal")
    toolset = gc.build_toolset(turn_context(env2))
    assert set(toolset.tools) == set(cc.READ_TOOLS + cc.WRITE_TOOLS)
    for name, tool in toolset.tools.items():
        assert cc.DATA_NOTE in tool.description
        assert (cc.WRITE_NOTE in tool.description) == (name in cc.WRITE_TOOLS)


def test_type_registers_contract():
    assert KIND.activity == cc.ACTIVITY
    for activity in cc.ACTIVITY:
        assert ca._REGISTRY[activity.tool] is activity


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
async def test_list_events_in_utc(graph):
    env = await setup()
    tools = tools_for(env)
    graph.on("GET", "/me/calendarView", (200, {"value": [event(), event("AAMk-ev2"),
                                                          {"id": "no good"}]}))
    answer = await tools.calendar_list_events("2026-12-28T00:00:00+01:00",
                                              "2026-12-29T00:00:00+01:00", limit=1)
    assert answer["more"] is True
    assert answer["events"] == [{
        "id": "AAMk-ev1=", "subject": SUBJECT, "start": "2026-12-28T09:00:00Z",
        "end": "2026-12-28T10:00:00Z", "location": "Room 4",
        "organizer": {"name": "Alice", "address": "alice@example.com"}, "is_online": True,
        "attendees": 2, "show_as": "busy", "is_cancelled": False}]
    params = graph.requests[0].url.params
    assert params["startDateTime"] == "2026-12-27T23:00:00Z"
    assert params["endDateTime"] == "2026-12-28T23:00:00Z"
    assert 'outlook.timezone="UTC"' in graph.requests[0].headers["prefer"]


@pytest.mark.parametrize("start,end,expected", [
    ("2026-12-01T00:00:00Z", "2027-01-02T00:00:00Z", "window_too_long"),
    ("2026-12-28T00:00:00", "2026-12-29T00:00:00Z", "invalid_argument"),
    ("2026-12-28", "2026-12-29T00:00:00Z", "invalid_argument"),
    ("2026-12-29T00:00:00Z", "2026-12-28T00:00:00Z", "invalid_argument"),
    ("tomorrow", "2026-12-29T00:00:00Z", "invalid_argument"),
])
async def test_window_rules(graph, start, end, expected):
    env = await setup()
    tools = tools_for(env)
    assert code(await tools.calendar_list_events(start, end)) == expected
    assert graph.requests == []


async def test_window_cap_follows_the_config(graph):
    env = await setup(max_window_days=62)
    tools = tools_for(env)
    graph.on("GET", "/me/calendarView", (200, {"value": []}))
    answer = await tools.calendar_list_events("2026-12-01T00:00:00Z", "2027-01-30T00:00:00Z")
    assert answer == {"events": [], "more": False}


async def test_get_event_with_attendees_and_body_parts(graph):
    env = await setup()
    tools = tools_for(env)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event(
        body={"content": "d" * 25_000 + "\u202e"})))
    first = await tools.calendar_get_event("AAMk-ev1=")
    assert first["attendees"] == [
        {"name": "Bob", "address": "bob@example.com", "type": "required",
         "response": "accepted"},
        {"name": "Dan", "address": "dan@example.org", "type": "optional", "response": "none"}]
    assert first["is_organizer"] is True
    assert first["body_chars"] == 25_000 and first["next_start"] == 20_000
    second = await tools.calendar_get_event("AAMk-ev1=", start=20_000)
    assert second["body"] == "d" * 5_000 and second["next_start"] is None
    assert code(await tools.calendar_get_event("../x")) == "invalid_argument"


async def test_find_free_time(graph):
    env = await setup()
    tools = tools_for(env)
    graph.on("POST", "/me/findMeetingTimes", 429, (200, {"meetingTimeSuggestions": [
        {"confidence": 100.0, "meetingTimeSlot": {
            "start": {"dateTime": "2026-12-28T13:00:00.0000000", "timeZone": "UTC"},
            "end": {"dateTime": "2026-12-28T13:30:00.0000000", "timeZone": "UTC"}}}],
        "emptySuggestionsReason": ""}))
    answer = await tools.calendar_find_free_time(
        ["bob@example.com"], "2026-12-28T08:00:00Z", "2026-12-28T17:00:00Z", 30)
    assert answer == {"slots": [{"start": "2026-12-28T13:00:00Z",
                                 "end": "2026-12-28T13:30:00Z", "confidence": 100.0}]}
    sent = json.loads(graph.requests[-1].content)
    assert sent["meetingDuration"] == "PT30M" and sent["maxCandidates"] == 5
    assert sent["timeConstraint"]["timeSlots"][0]["start"] == {
        "dateTime": "2026-12-28T08:00:00", "timeZone": "UTC"}
    assert len(graph.requests) == 2  # the 429 repeated: it changes nothing


@pytest.mark.parametrize("kwargs,argument", [
    ({"duration_minutes": 10}, "duration_minutes"), ({"duration_minutes": 481},
                                                     "duration_minutes"),
    ({"attendees": []}, "attendees"),
    ({"attendees": [f"u{i}@example.com" for i in range(21)]}, "attendees"),
    ({"limit": 21}, "limit"),
])
async def test_find_free_time_refusals(graph, kwargs, argument):
    env = await setup()
    tools = tools_for(env)
    args = {"attendees": ["bob@example.com"], "start": "2026-12-28T08:00:00Z",
            "end": "2026-12-28T17:00:00Z", "duration_minutes": 30, **kwargs}
    answer = await tools.calendar_find_free_time(**args)
    assert code(answer) == "invalid_argument" and answer["error"]["argument"] == argument


# ---------------------------------------------------------------------------
# Proposals
# ---------------------------------------------------------------------------
async def test_create_proposes_in_utc(graph):
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools = tools_for(env, cards)
    answer = await tools.calendar_create_event(
        SUBJECT, "2026-12-28T10:00:00+01:00", "2026-12-28T11:00:00+01:00",
        attendees=["bob@example.com"], location="Room 4", body=DESCRIPTION,
        online_meeting=True)
    assert answer["status"] == "awaiting_confirmation" and graph.requests == []
    (args,) = await stored_args()
    assert args == {"account": "alice@example.com", "subject": SUBJECT,
                    "start": "2026-12-28T09:00:00Z", "end": "2026-12-28T10:00:00Z",
                    "attendees": ["bob@example.com"], "location": "Room 4",
                    "body": DESCRIPTION, "online_meeting": True}
    assert cards[0]["title"] == "Create meeting"
    assert cards[0]["fields"] == [
        {"label": "Subject", "value": SUBJECT},
        {"label": "Start", "value": "Mon 28 Dec 2026, 09:00 UTC"},
        {"label": "End", "value": "Mon 28 Dec 2026, 10:00 UTC"},
        {"label": "Attendees", "value": ["bob@example.com"]},
        {"label": "Location", "value": "Room 4"}, {"label": "Online meeting", "value": True}]
    assert cards[0]["body"] == DESCRIPTION


async def test_attendee_domains_at_proposal(graph):
    env = await setup(attendee_domains=["example.com"])
    tools = tools_for(env)
    refused = await tools.calendar_create_event(
        SUBJECT, "2026-12-28T10:00:00Z", "2026-12-28T11:00:00Z", attendees=["dan@example.org"])
    assert code(refused) == "recipient_not_allowed"
    ok = await tools.calendar_create_event(
        SUBJECT, "2026-12-28T10:00:00Z", "2026-12-28T11:00:00Z", attendees=["bob@example.com"])
    assert ok["status"] == "awaiting_confirmation"


@pytest.mark.parametrize("start,end,expected", [
    ("2026-12-28T10:00:00", "2026-12-28T11:00:00Z", "invalid_argument"),
    ("2026-12-28T11:00:00Z", "2026-12-28T10:00:00Z", "invalid_argument"),
    ("2026-12-01T10:00:00Z", "2027-01-15T10:00:00Z", "window_too_long"),
])
async def test_create_time_rules(graph, start, end, expected):
    env = await setup()
    tools = tools_for(env)
    assert code(await tools.calendar_create_event(SUBJECT, start, end)) == expected
    assert await stored_args() == []


async def test_update_card_shows_before_and_after(graph):
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools = tools_for(env, cards)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event()))
    answer = await tools.calendar_update_event(
        "AAMk-ev1=", start="2026-12-28T11:00:00+01:00", end="2026-12-28T12:00:00+01:00",
        add_attendees=["carol@example.com"], remove_attendees=["DAN@example.org"])
    assert answer["status"] == "awaiting_confirmation"
    (args,) = await stored_args()
    assert args["etag"] == ETAG
    assert args["before"]["start"] == "2026-12-28T09:00:00Z"
    assert args["after"]["start"] == "2026-12-28T10:00:00Z"
    assert args["after"]["attendees"] == ["bob@example.com", "carol@example.com"]
    assert args["before"]["types"] == ["required", "optional"]
    assert args["after"]["types"] == ["required", "required"]
    assert args["body"] is None
    assert cards[0]["title"] == "Change meeting"
    assert cards[0]["fields"] == [
        {"label": "Meeting", "value": SUBJECT},
        {"label": "Start before", "value": "Mon 28 Dec 2026, 09:00 UTC"},
        {"label": "Start after", "value": "Mon 28 Dec 2026, 10:00 UTC"},
        {"label": "End before", "value": "Mon 28 Dec 2026, 10:00 UTC"},
        {"label": "End after", "value": "Mon 28 Dec 2026, 11:00 UTC"},
        {"label": "Attendees added", "value": ["carol@example.com"]},
        {"label": "Attendees removed", "value": ["dan@example.org"]},
        {"label": "Attendees after", "value": ["bob@example.com", "carol@example.com"]}]
    assert [r.method for r in graph.requests] == ["GET"]


@pytest.mark.parametrize("graph_event,kwargs,expected", [
    ({"isOrganizer": False}, {"subject": "New"}, "not_organizer"),
    ({"isCancelled": True}, {"subject": "New"}, "invalid_argument"),
    ({}, {}, "invalid_argument"),
    ({}, {"subject": SUBJECT}, "invalid_argument"),
    ({}, {"remove_attendees": ["zoe@example.com"]}, "invalid_argument"),
    ({"@odata.etag": None}, {"subject": "New"}, "invalid_argument"),
    ({}, {"end": "2026-12-28T08:00:00Z"}, "invalid_argument"),
])
async def test_update_refusals(graph, graph_event, kwargs, expected):
    env = await setup()
    tools = tools_for(env)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event(**graph_event)))
    assert code(await tools.calendar_update_event("AAMk-ev1=", **kwargs)) == expected
    assert await stored_args() == []


ROOM = {"emailAddress": {"name": "Room 4", "address": "room4@example.com"}, "type": "resource",
        "status": {"response": "accepted"}}


async def test_update_keeps_each_attendees_type(graph):
    # An optional attendee and a room stay what they are when somebody is
    # added: the PATCH sends each with its own type, the new one required,
    # and the card names the types it sends.
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools = tools_for(env, cards)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event(attendees=[*event()["attendees"], ROOM])))
    answer = await tools.calendar_update_event("AAMk-ev1=", add_attendees=["carol@example.com"])
    assert answer["status"] == "awaiting_confirmation"
    (args,) = await stored_args()
    assert args["before"]["types"] == ["required", "optional", "resource"]
    assert args["after"]["types"] == ["required", "optional", "resource", "required"]
    assert cards[0]["fields"][-1] == {"label": "Attendees after", "value": [
        "bob@example.com", "dan@example.org (optional)", "room4@example.com (resource)",
        "carol@example.com"]}
    graph.requests.clear()
    graph.on("PATCH", "/me/events/AAMk-ev1=", (200, {"id": "AAMk-ev1="}))
    assert await gc.execute(cc.UPDATE, args, execute_context(env)) == {"outcome": "updated"}
    (request,) = graph.requests
    assert json.loads(request.content) == {"attendees": [
        {"emailAddress": {"address": "bob@example.com"}, "type": "required"},
        {"emailAddress": {"address": "dan@example.org"}, "type": "optional"},
        {"emailAddress": {"address": "room4@example.com"}, "type": "resource"},
        {"emailAddress": {"address": "carol@example.com"}, "type": "required"}]}


@pytest.mark.parametrize("node", [
    {"emailAddress": {"address": "eve@example.com"}},
    {"emailAddress": {"address": "eve@example.com"}, "type": "chair"},
    {"emailAddress": {"address": "eve@example.com"}, "type": None},
])
async def test_update_refuses_an_attendee_type_it_cannot_keep(graph, node):
    env = await setup()
    tools = tools_for(env)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event(attendees=[node])))
    assert code(await tools.calendar_update_event("AAMk-ev1=", subject="New")) == (
        "invalid_argument")
    assert await stored_args() == []


async def test_update_checks_every_attendee_domain(graph):
    env = await setup(attendee_domains=["example.com"])
    tools = tools_for(env)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event()))
    # Dan (example.org) stays on the meeting and would be notified.
    assert code(await tools.calendar_update_event("AAMk-ev1=", subject="New")) == (
        "recipient_not_allowed")
    ok = await tools.calendar_update_event("AAMk-ev1=", subject="New",
                                           remove_attendees=["dan@example.org"])
    assert ok["status"] == "awaiting_confirmation"


async def test_cancel_by_a_non_organizer_is_refused_at_proposal(graph):
    env = await setup()
    tools = tools_for(env)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event(isOrganizer=False)))
    assert code(await tools.calendar_cancel_event("AAMk-ev1=")) == "not_organizer"
    assert await stored_args() == []


async def test_cancel_card(graph):
    env = await setup()
    cards: list[dict[str, Any]] = []
    tools = tools_for(env, cards)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event()))
    answer = await tools.calendar_cancel_event("AAMk-ev1=", comment="Sorry, moved.")
    assert answer["status"] == "awaiting_confirmation"
    assert cards[0]["title"] == "Cancel meeting"
    assert cards[0]["fields"] == [
        {"label": "Meeting", "value": SUBJECT},
        {"label": "Start", "value": "Mon 28 Dec 2026, 09:00 UTC"},
        {"label": "End", "value": "Mon 28 Dec 2026, 10:00 UTC"},
        {"label": "Attendees notified", "value": ["bob@example.com", "dan@example.org"]}]
    assert cards[0]["body"] == "Sorry, moved."


@pytest.mark.parametrize("stored,shown", [
    ("2027-01-05T09:00:00Z", "Tue 5 Jan 2027, 09:00 UTC"),
    ("2026-12-28T23:59:00Z", "Mon 28 Dec 2026, 23:59 UTC"),
    ("2024-02-29T00:00:00Z", "Thu 29 Feb 2024, 00:00 UTC"),
    # Seconds are shown only when there are any, so two times never read alike.
    ("2027-01-05T09:00:30Z", "Tue 5 Jan 2027, 09:00:30 UTC"),
    # Anything not of the stored UTC form is shown as it is.
    ("2027-01-05", "2027-01-05"),
    ("2027-01-05T09:00:00+01:00", "2027-01-05T09:00:00+01:00"),
    ("2027-02-30T09:00:00Z", "2027-02-30T09:00:00Z"),
    ("", ""),
])
def test_card_time_text(stored, shown):
    assert cc.card_time(stored) == shown


def test_card_times_leave_the_stored_arguments_alone():
    # Only the card's text changes: the arguments (and so the digest and
    # what Graph receives) keep the stored UTC form.
    args = {**CREATE_ARGS, "start": "2027-01-05T09:00:00Z", "end": "2027-01-05T09:30:00Z"}
    before = json.dumps(args, sort_keys=True)
    shown = cc.card(cc.CREATE, args)
    assert json.dumps(args, sort_keys=True) == before
    values = {f["label"]: f["value"] for f in shown["fields"]}
    assert values["Start"] == "Tue 5 Jan 2027, 09:00 UTC"
    assert values["End"] == "Tue 5 Jan 2027, 09:30 UTC"
    cancel = cc.card(cc.CANCEL, {"account": "", "subject": "s", "start": "2027-01-05",
                                 "end": "2027-01-06", "attendees": [], "comment": ""})
    assert [f["value"] for f in cancel["fields"][1:3]] == ["2027-01-05", "2027-01-06"]


def test_an_update_that_moves_by_seconds_shows_two_different_times():
    side = {"subject": "a", "start": "2027-01-05T09:00:00Z", "end": "2027-01-05T10:00:00Z",
            "location": "", "attendees": [], "types": []}
    args = {"account": "", "event_id": "AAMk-ev1=", "etag": "e",
            "before": side, "after": {**side, "start": "2027-01-05T09:00:30Z"}, "body": None}
    values = {f["label"]: f["value"] for f in cc.card(cc.UPDATE, args)["fields"]}
    assert values["Start before"] == "Tue 5 Jan 2027, 09:00 UTC"
    assert values["Start after"] == "Tue 5 Jan 2027, 09:00:30 UTC"


# ---------------------------------------------------------------------------
# The executor
# ---------------------------------------------------------------------------
CREATE_ARGS = {"account": "alice@example.com", "subject": SUBJECT,
               "start": "2026-12-28T09:00:00Z", "end": "2026-12-28T10:00:00Z",
               "attendees": ["bob@example.com"], "location": "", "body": DESCRIPTION,
               "online_meeting": False}


async def test_execute_create_once(graph):
    env = await setup()
    graph.on("POST", "/me/events", (201, {"id": "AAMk-new"}))
    assert await gc.execute(cc.CREATE, CREATE_ARGS, execute_context(env)) == {
        "outcome": "created"}
    (request,) = graph.requests
    assert json.loads(request.content) == {
        "subject": SUBJECT, "body": {"contentType": "Text", "content": DESCRIPTION},
        "start": {"dateTime": "2026-12-28T09:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-12-28T10:00:00", "timeZone": "UTC"},
        "attendees": [{"emailAddress": {"address": "bob@example.com"}, "type": "required"}],
        "isOnlineMeeting": False}


@pytest.mark.parametrize("answer,outcome", [
    (500, "outcome_unknown"), (httpx.ReadTimeout("x"), "outcome_unknown"),
    (200, "outcome_unknown"), (403, "forbidden"), (429, "throttled"),
    (httpx.ConnectError("x"), "provider_error"),
])
async def test_execute_create_outcomes_never_repeat(graph, answer, outcome):
    env = await setup()
    graph.on("POST", "/me/events", answer)
    assert await gc.execute(cc.CREATE, CREATE_ARGS, execute_context(env)) == {
        "outcome": outcome}
    assert len(graph.requests) == 1


async def test_execute_rechecks_attendee_domains(graph):
    env = await setup()
    result = await gc.execute(cc.CREATE, CREATE_ARGS,
                              execute_context(env, attendee_domains=["example.org"]))
    assert result == {"outcome": "recipient_not_allowed"}
    assert await gc.execute(cc.CREATE, CREATE_ARGS, execute_context(env, allow_write=False)) == {
        "outcome": "not_allowed"}
    assert graph.requests == []


async def _update_args(graph, tools) -> dict[str, Any]:
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event()))
    await tools.calendar_update_event("AAMk-ev1=", subject="Board review (moved)",
                                      body="New agenda")
    (args,) = await stored_args()
    graph.requests.clear()
    return args


async def test_execute_update_is_a_patch_with_if_match(graph):
    env = await setup()
    args = await _update_args(graph, tools_for(env))
    graph.on("PATCH", "/me/events/AAMk-ev1=", (200, {"id": "AAMk-ev1="}))
    assert await gc.execute(cc.UPDATE, args, execute_context(env)) == {"outcome": "updated"}
    (request,) = graph.requests
    assert request.headers["if-match"] == ETAG
    assert json.loads(request.content) == {
        "subject": "Board review (moved)", "body": {"contentType": "Text", "content": "New agenda"}}


async def test_execute_update_412_is_event_changed(graph):
    env = await setup()
    args = await _update_args(graph, tools_for(env))
    graph.on("PATCH", "/me/events/AAMk-ev1=", 412)
    assert await gc.execute(cc.UPDATE, args, execute_context(env)) == {
        "outcome": "event_changed"}
    assert len(graph.requests) == 1


async def test_execute_cancel_reads_the_etag_first(graph):
    env = await setup()
    tools = tools_for(env)
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event()))
    await tools.calendar_cancel_event("AAMk-ev1=", comment="Moved")
    (args,) = await stored_args()
    graph.requests.clear()
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event(**{"@odata.etag": 'W/"other"'})),
             (200, event()))
    graph.on("POST", "/me/events/AAMk-ev1=/cancel", 202)
    assert await gc.execute(cc.CANCEL, args, execute_context(env)) == {"outcome": "event_changed"}
    assert graph.sent("POST", "/me/events/AAMk-ev1=/cancel") == []
    assert await gc.execute(cc.CANCEL, args, execute_context(env)) == {"outcome": "cancelled"}
    (cancel,) = graph.sent("POST", "/me/events/AAMk-ev1=/cancel")
    assert json.loads(cancel.content) == {"comment": "Moved"}


# A PATCH expects 200: there an empty 200 is the success, a 204 the odd 2xx.
PATCH_FAILURES = [f for f in FAILURES if f[0] != 200] + [(204, "outcome_unknown")]


@pytest.mark.parametrize("answer,outcome", PATCH_FAILURES)
async def test_execute_update_outcomes_never_repeat(graph, answer, outcome):
    env = await setup()
    args = await _update_args(graph, tools_for(env))
    graph.on("PATCH", "/me/events/AAMk-ev1=", answer)
    assert await gc.execute(cc.UPDATE, args, execute_context(env)) == {"outcome": outcome}
    assert len(graph.requests) == 1


async def _cancel_args(graph, tools) -> dict[str, Any]:
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event()))
    await tools.calendar_cancel_event("AAMk-ev1=", comment="Moved")
    (args,) = await stored_args()
    graph.requests.clear()
    return args


@pytest.mark.parametrize("answer,outcome", FAILURES)
async def test_execute_cancel_outcomes_never_repeat(graph, answer, outcome):
    env = await setup()
    args = await _cancel_args(graph, tools_for(env))
    graph.on("POST", "/me/events/AAMk-ev1=/cancel", answer)
    assert await gc.execute(cc.CANCEL, args, execute_context(env)) == {"outcome": outcome}
    assert len(graph.sent("POST", "/me/events/AAMk-ev1=/cancel")) == 1


@pytest.mark.parametrize("answer,outcome", [
    (httpx.ReadTimeout("x"), "provider_error"), (500, "provider_error"),
    (429, "throttled"), (404, "not_found"),
])
async def test_execute_cancel_etag_read_failure_is_not_sent(graph, answer, outcome):
    env = await setup()
    args = await _cancel_args(graph, tools_for(env))
    graph.on("GET", "/me/events/AAMk-ev1=", answer)
    graph.on("POST", "/me/events/AAMk-ev1=/cancel", 202)
    assert await gc.execute(cc.CANCEL, args, execute_context(env)) == {"outcome": outcome}
    assert len(graph.sent("GET", "/me/events/AAMk-ev1=")) == 1
    assert graph.sent("POST", "/me/events/AAMk-ev1=/cancel") == []
    assert graph.waits == []  # type: ignore[attr-defined]


async def test_execute_cancel_etag_read_has_its_own_short_budget(graph, monkeypatch):
    env = await setup()
    args = await _cancel_args(graph, tools_for(env))
    deadlines: list[tuple[str, float]] = []
    real = gh.GraphClient._exchange

    async def spy(self, method, path, **kwargs):
        deadlines.append((method, kwargs.get("deadline", gh.TIMEOUT_SECONDS)))
        return await real(self, method, path, **kwargs)

    monkeypatch.setattr(gh.GraphClient, "_exchange", spy)
    graph.on("POST", "/me/events/AAMk-ev1=/cancel", 202)
    assert await gc.execute(cc.CANCEL, args, execute_context(env)) == {"outcome": "cancelled"}
    assert deadlines == [("GET", gh.PRE_SEND_TIMEOUT_SECONDS), ("POST", gh.TIMEOUT_SECONDS)]


@pytest.mark.parametrize("action,broken", [
    (cc.CREATE, {**CREATE_ARGS, "start": "tomorrow"}),
    (cc.CREATE, {**CREATE_ARGS, "body": None}),
    (cc.CREATE, {k: v for k, v in CREATE_ARGS.items() if k != "subject"}),
    (cc.UPDATE, {"account": "", "event_id": "AAMk-ev1=", "etag": ETAG, "body": None,
                 "before": {"subject": "a", "start": "2026-12-28T09:00:00Z",
                            "end": "2026-12-28T10:00:00Z", "location": "",
                            "attendees": ["bob@example.com"], "types": ["required"]},
                 "after": {"subject": "a", "start": "2026-12-28T09:00:00Z",
                           "end": "2026-12-28T10:00:00Z", "location": "",
                           "attendees": ["bob@example.com", "eve@example.com"],
                           "types": ["required"]}}),
    (cc.CANCEL, {"account": "", "event_id": "AAMk-ev1=", "etag": "no-quotes", "subject": "a",
                 "start": "x", "end": "y", "attendees": [], "comment": ""}),
    (cc.CANCEL, {"account": "", "event_id": "AAMk ev1", "etag": ETAG, "subject": "a",
                 "start": "x", "end": "y", "attendees": [], "comment": ""}),
])
async def test_execute_checks_the_stored_request_before_sending(graph, action, broken):
    env = await setup()
    assert await gc.execute(action, broken, execute_context(env)) == {"outcome": "not_allowed"}
    assert graph.requests == []


async def test_execute_lets_a_late_error_reach_the_mechanism(graph, monkeypatch):
    # Anything raised by or after the call is not "not sent": it reaches the
    # confirmation mechanism, which records the outcome as unknown.
    env = await setup()

    async def broken_write(self, *args, **kwargs):
        raise KeyError("late")

    monkeypatch.setattr(gh.GraphClient, "write", broken_write)
    with pytest.raises(KeyError):
        await gc.execute(cc.CREATE, CREATE_ARGS, execute_context(env))


async def test_execute_401_on_a_patch_is_sign_in_required(graph):
    env = await setup()
    args = await _update_args(graph, tools_for(env))
    graph.on("PATCH", "/me/events/AAMk-ev1=", httpx.Response(401))
    assert await gc.execute(cc.UPDATE, args, execute_context(env)) == {
        "outcome": "sign_in_required"}
    assert len(graph.requests) == 1


async def test_execute_without_token_is_sign_in_required(graph):
    env = await setup(signed_in=False)
    assert await gc.execute(cc.CREATE, CREATE_ARGS, execute_context(env)) == {
        "outcome": "sign_in_required"}
    assert graph.requests == []


async def test_click_through_confirmations_creates_once(graph):
    env = await setup()
    proposed = await tools_for(env).calendar_create_event(
        SUBJECT, "2026-12-28T10:00:00Z", "2026-12-28T11:00:00Z", attendees=["bob@example.com"])
    graph.on("POST", "/me/events", (201, {"id": "AAMk-new"}))
    async with SessionLocal() as db:
        card = await cf.get_card(db, principal=ALICE, conversation_id=env["cid"],
                                 confirmation_id=proposed["confirmation_id"])
        done = await cf.decide(db, principal=ALICE, conversation_id=env["cid"],
                               confirmation_id=proposed["confirmation_id"],
                               decision="confirm", digest=card["digest"], advanced=False)
    assert done["status"] == "done" and done["outcome"]["code"] == "created"
    assert len(graph.sent("POST", "/me/events")) == 1


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------
def test_previews_keep_no_body_or_attendee():
    shown = ca.preview_args("work_cal_calendar_create_event", {
        "subject": SUBJECT, "start": "2026-12-28T10:00:00Z", "end": "2026-12-28T11:00:00Z",
        "attendees": ["bob@example.com"], "body": DESCRIPTION, "location": "Room 4"})
    text = json.dumps(shown)
    for secret in (SUBJECT, "bob@example.com", DESCRIPTION, "Room 4"):
        assert secret not in text
    assert shown["start"] == "2026-12-28T10:00:00Z"
    assert ca.activity_summary("work_cal_calendar_list_events",
                               {"events": [{"id": "a"}], "more": False}) == (
        "calendar_list_events: 1 events")
    assert ca.activity_summary("work_cal_calendar_get_event", {"id": "a", "body_chars": 3}) == (
        "calendar_get_event: 1 event, 3 chars")
    assert ca.activity_summary("work_cal_calendar_find_free_time", {"slots": []}) == (
        "calendar_find_free_time: 0 slots")
    assert ca.activity_summary("work_cal_calendar_cancel_event", mc.error("not_organizer")) == (
        "error: not_organizer")
    assert ca.activity_summary("work_cal_calendar_list_events", mc.error("window_too_long")) == (
        "error: window_too_long")


async def test_no_event_text_in_logs(graph, caplog):
    caplog.set_level(logging.DEBUG)
    env = await setup()
    tools = tools_for(env)
    graph.on("GET", "/me/events/AAMk-ev1=", httpx.Response(500, text="graph-detail-55"),
             (200, event()))
    graph.on("POST", "/me/events", httpx.Response(503, text="graph-detail-55"))
    assert code(await tools.calendar_get_event("AAMk-ev1=")) == "provider_error"
    await tools.calendar_get_event("AAMk-ev1=")
    assert await gc.execute(cc.CREATE, CREATE_ARGS, execute_context(env)) == {
        "outcome": "outcome_unknown"}
    text = "\n".join(r.getMessage() for r in caplog.records
                     if not r.name.startswith(("aiosqlite", "sqlalchemy")))
    for secret in ("graph-detail-55", SUBJECT, DESCRIPTION, "bob@example.com", "AAMk-ev1",
                   "graph.microsoft.com", "token-alice"):
        assert secret not in text


def test_card_rejects_another_shape():
    with pytest.raises(ValueError):
        KIND.card(cc.CREATE, {"subject": 1})
    with pytest.raises(ValueError):
        KIND.card(cc.UPDATE, {"before": {}})
    side = {"subject": "a", "start": "2026-12-28T09:00:00Z", "end": "2026-12-28T10:00:00Z",
            "location": "", "attendees": ["bob@example.com"]}
    untyped = {"account": "", "event_id": "AAMk-ev1=", "etag": ETAG, "body": None,
               "before": side, "after": {**side, "subject": "b"}}
    with pytest.raises(ValueError):
        KIND.card(cc.UPDATE, untyped)
    assert KIND.recheck(cc.UPDATE, untyped, {}) == "not_allowed"
    typed = {**untyped, "before": {**side, "types": ["required"]},
             "after": {**side, "subject": "b", "types": ["optional"]}}
    assert KIND.recheck(cc.UPDATE, typed, {}) is None
    assert KIND.recheck(cc.UPDATE, {**typed, "after": {**typed["after"], "types": ["chair"]}},
                        {}) == "not_allowed"
    assert KIND.recheck(cc.CREATE, {**CREATE_ARGS, "attendees": ["Bob <bob@example.com>"]},
                        {}) == "not_allowed"
    with pytest.raises(ValueError):
        KIND.card("mail_send", CREATE_ARGS)
    assert KIND.recheck(cc.UPDATE, {"after": "x"}, {}) == "not_allowed"


# ---------------------------------------------------------------------------
# Least privilege: what a sign-in asks for, and a token that lacks the write
# ---------------------------------------------------------------------------
READ_SCOPES = ("offline_access", "openid", "profile", "User.Read", "Calendars.Read",
               "Calendars.Read.Shared")
WRITE_SCOPES = ("offline_access", "openid", "profile", "User.Read", "Calendars.ReadWrite",
                "Calendars.Read.Shared")


def test_scopes_follow_allow_write():
    assert KIND.scopes({}) == READ_SCOPES
    assert KIND.scopes({"allow_write": False}) == READ_SCOPES
    assert KIND.scopes({"allow_write": "true"}) == READ_SCOPES
    assert KIND.scopes({"allow_write": True}) == WRITE_SCOPES
    assert KIND.describe()["scopes"] == list(READ_SCOPES)


async def _grant(env: dict[str, Any], scope: str) -> None:
    async with SessionLocal() as s:
        await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == env["key"])
                        .values(scope=scope))
        await s.commit()


async def test_one_consent_covers_mail_and_calendar_on_one_client():
    # A mail entry and two calendar entries (one read-only, one writing) on
    # one app registration: one key, each scope asked once.
    cal = await h.make_connector(calendar_entry("cal_read", allow_write=False))
    await h.make_connector(h.mail_entry("work_mail", allow_send=True))
    key = KIND.sign_in_key(json.loads(cal.config_json))
    spec = await signin.spec_for_key(key)
    assert spec["scope"].split() == [*READ_SCOPES, "Mail.ReadWrite", "Mail.Send"]
    await h.make_connector(calendar_entry("cal_write", allow_write=True))
    spec = await signin.spec_for_key(key)
    assert spec["scope"].split() == [*READ_SCOPES, "Calendars.ReadWrite", "Mail.ReadWrite",
                                     "Mail.Send"]


async def test_switching_write_on_asks_a_read_only_sign_in_again(graph):
    # A user signed in while the entry was read-only; the admin then allows
    # writing: the entry needs a new sign-in (the Connectors page offers it)
    # and the turn does not attach it, so no write can be proposed.
    env = await setup(allow_write=False)
    await _grant(env, " ".join(READ_SCOPES))
    async with SessionLocal() as s:
        token = await get_user_token(s, ALICE, env["key"])
    _kind, status, _account = signin.status_for(env["row"], enabled=True, token=token)
    assert status == "connected"
    on = await h.make_connector(calendar_entry("cal_on", allow_write=True))
    _kind, status, _account = signin.status_for(on, enabled=True, token=token)
    assert status == "needs_consent"
    await _grant(env, " ".join(WRITE_SCOPES))
    async with SessionLocal() as s:
        token = await get_user_token(s, ALICE, env["key"])
    assert signin.status_for(on, enabled=True, token=token)[1] == "connected"


@pytest.mark.parametrize("action", [cc.CREATE, cc.UPDATE, cc.CANCEL])
async def test_execute_with_a_read_only_sign_in_is_sign_in_required(graph, action):
    # The last line: a write whose stored sign-in lacks Calendars.ReadWrite
    # is "sign in again", decided before anything is sent (never Graph's 403).
    env = await setup()
    tools = tools_for(env)
    if action == cc.CREATE:
        args = CREATE_ARGS
    elif action == cc.UPDATE:
        args = await _update_args(graph, tools)
    else:
        args = await _cancel_args(graph, tools)
    await _grant(env, " ".join(READ_SCOPES))
    graph.requests.clear()
    assert await gc.execute(action, args, execute_context(env)) == {
        "outcome": "sign_in_required"}
    assert graph.requests == []
    await _grant(env, "https://graph.microsoft.com/Calendars.ReadWrite User.Read")
    graph.on("POST", "/me/events", (201, {"id": "AAMk-new"}))
    graph.on("PATCH", "/me/events/AAMk-ev1=", (200, {"id": "AAMk-ev1="}))
    graph.on("GET", "/me/events/AAMk-ev1=", (200, event()))
    graph.on("POST", "/me/events/AAMk-ev1=/cancel", 202)
    assert (await gc.execute(action, args, execute_context(env)))["outcome"] in (
        "created", "updated", "cancelled")


async def test_a_403_on_a_write_is_the_fixed_forbidden_outcome(graph):
    env = await setup()
    graph.on("POST", "/me/events", httpx.Response(403, text="graph-detail-ErrorAccessDenied"))
    assert await gc.execute(cc.CREATE, CREATE_ARGS, execute_context(env)) == {
        "outcome": "forbidden"}


async def test_a_writing_sign_in_still_serves_a_read_only_entry(graph):
    env = await setup(allow_write=False)
    await _grant(env, " ".join(WRITE_SCOPES))
    async with SessionLocal() as s:
        token = await get_user_token(s, ALICE, env["key"])
    assert signin.status_for(env["row"], enabled=True, token=token)[1] == "connected"
