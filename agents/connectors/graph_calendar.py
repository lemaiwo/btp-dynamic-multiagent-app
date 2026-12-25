"""The connector type ``outlook_calendar``: the signed-in user's Outlook
calendar over Microsoft Graph, as ``agents/connectors/calendar_contract.py``
says (tools, times, stored arguments, cards, refusal codes).

**What runs in the turn**: ``calendar_list_events`` (``GET
/me/calendarView``), ``calendar_get_event`` (``GET /me/events/{id}``) and
``calendar_find_free_time`` (``POST /me/findMeetingTimes``, which changes
nothing and is retried like a read). **What only proposes** (with
``allow_write``): create, update and cancel; update and cancel read the event
first (its subject, times, attendees and ``@odata.etag`` go into the stored
arguments and the card) and are refused for an event the user does not
organize (``not_organizer``) or that is cancelled.

**What a click does** (:func:`execute`, the stored arguments, ONCE): ``POST
/me/events`` (201: ``created``); ``PATCH /me/events/{id}`` of what differs,
with ``If-Match: <etag>`` (200: ``updated``; 412: ``event_changed``); for a
cancel a fresh read whose etag must still be the stored one
(``event_changed``), then ``POST /me/events/{id}/cancel`` (202:
``cancelled``). The attendee domains are checked again right before the call.

**Graph permissions** (delegated; ``OutlookCalendarType.scopes``):
``Calendars.Read`` (list and get, the body included) while ``allow_write`` is
off, ``Calendars.ReadWrite`` (the same reads plus create, PATCH and cancel)
while it is on; a write whose stored sign-in lacks ``Calendars.ReadWrite`` is
``sign_in_required`` before anything is sent; ``Calendars.Read.Shared`` (the
attendees' free/busy of ``findMeetingTimes``), ``User.Read``.

Calendar text is data: it reaches the model only through
``bitbucket_tools._shown_text``; nothing of an event reaches a log line.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from agents.bitbucket_tools import _shown_text
from agents.connectors import calendar_contract as cc
from agents.connectors import confirmations as cf
from agents.connectors import mail_contract as mc
from agents.connectors.graph_http import (
    GraphClient,
    GraphError,
    account_label,
    is_id,
    lacks_write_consent,
    outcome_of,
    segment,
)
from agents.oauth2 import OAuthAuthorizationRequired
from agents.tool_results import result_chars

logger = logging.getLogger(__name__)

TYPE_NAME = "outlook_calendar"
MAX_RESULT_CHARS = 60_000
START_MAX = 50_000_000
PREFER = {"Prefer": 'outlook.timezone="UTC", outlook.body-content-type="text"'}
LIST_FIELDS = ("id,subject,start,end,location,organizer,isOnlineMeeting,attendees,showAs,"
               "isCancelled")
GET_FIELDS = ("id,subject,start,end,location,organizer,isOnlineMeeting,attendees,showAs,"
              "isCancelled,isOrganizer,body")
STATE_FIELDS = "id,subject,start,end,location,attendees,isOrganizer,isCancelled"
_BIG = 10_000_000


# ---------------------------------------------------------------------------
# Reading Graph's answers
# ---------------------------------------------------------------------------
def _time(node: Any) -> str | None:
    """A ``dateTimeTimeZone`` in UTC as ``...Z``; None for any other form."""
    if not isinstance(node, dict) or node.get("timeZone") != "UTC":
        return None
    value = node.get("dateTime")
    if not isinstance(value, str) or len(value) < 19:
        return None
    text = value[:19] + "Z"
    return text if cc.is_utc_text(text) else None


def _graph_time(text: str) -> dict[str, str]:
    return {"dateTime": text[:-1], "timeZone": "UTC"}


def _address_of(node: Any) -> dict[str, str]:
    email = node.get("emailAddress") if isinstance(node, dict) else None
    if not isinstance(email, dict):
        return {"name": "", "address": ""}
    return {"name": _shown_text(email.get("name"), mc.NAME_MAX),
            "address": _shown_text(email.get("address"), mc.ADDRESS_MAX)}


def _location(event: dict[str, Any]) -> str:
    node = event.get("location")
    return _shown_text(node.get("displayName") if isinstance(node, dict) else "",
                       cc.LOCATION_MAX)


def _attendees(event: dict[str, Any]) -> tuple[list[str], list[str]] | None:
    """The attendees' addresses and types as read (resources included); None
    when an address is not usable or a type is not one of
    ``calendar_contract.ATTENDEE_TYPES``."""
    addresses: list[str] = []
    types: list[str] = []
    for node in event.get("attendees") or []:
        if not isinstance(node, dict) or node.get("type") not in cc.ATTENDEE_TYPES:
            return None
        email = node.get("emailAddress")
        try:
            addresses.append(mc.check_address(email.get("address") if isinstance(email, dict)
                                              else None))
        except mc.ArgumentError:
            return None
        types.append(node["type"])
    return addresses, types


def _attendee_nodes(addresses: list[str], types: list[str] | None = None,
                    ) -> list[dict[str, Any]]:
    """Graph's attendee list; each with its own type (``required`` when no
    types are given: a new meeting, free/busy)."""
    kinds = types if types is not None else ["required"] * len(addresses)
    return [{"emailAddress": {"address": a}, "type": t}
            for a, t in zip(addresses, kinds, strict=True)]


def _summary(event: dict[str, Any]) -> dict[str, Any]:
    show_as = event.get("showAs")
    attendees = event.get("attendees")
    return {
        "id": event["id"],
        "subject": _shown_text(event.get("subject"), mc.SHOWN_SUBJECT_MAX),
        "start": _time(event.get("start")),
        "end": _time(event.get("end")),
        "location": _location(event),
        "organizer": _address_of(event.get("organizer")),
        "is_online": event.get("isOnlineMeeting") is True,
        "attendees": len(attendees) if isinstance(attendees, list) else 0,
        "show_as": show_as if show_as in cc.SHOW_AS else "unknown",
        "is_cancelled": event.get("isCancelled") is True,
    }


def _too_large(result: dict[str, Any]) -> bool:
    return result_chars(result) > MAX_RESULT_CHARS


def _etag(event: dict[str, Any]) -> str | None:
    value = event.get("@odata.etag")
    return value if isinstance(value, str) and cc.ETAG_RE.fullmatch(value) else None


# ---------------------------------------------------------------------------
# The tools of one turn
# ---------------------------------------------------------------------------
class CalendarTools:
    """The tools of one entry for one turn (``turn.TurnContext``)."""

    def __init__(self, client: GraphClient, ctx: Any) -> None:
        self.client = client
        self.ctx = ctx

    @property
    def days(self) -> int:
        days = self.ctx.config.get("max_window_days")
        return days if type(days) is int and days > 0 else cc.WINDOW_DAYS_DEFAULT

    # -- reads ------------------------------------------------------------
    async def calendar_list_events(self, start: str, end: str, limit: int = 50) -> dict[str, Any]:
        try:
            begin, finish = cc.window(start, end, self.days)
            limit = mc.check_int(limit, "limit", 1, cc.LIST_LIMIT_MAX)
        except mc.ArgumentError as exc:
            return exc.as_error()
        try:
            data = await self.client.read("/me/calendarView", headers=PREFER, params={
                "startDateTime": cc.utc_text(begin), "endDateTime": cc.utc_text(finish),
                "$select": LIST_FIELDS, "$orderby": "start/dateTime",
                "$top": str(limit + 1)})
        except GraphError as exc:
            return mc.error(exc.code)
        found = data.get("value")
        events = [_summary(e) for e in (found if isinstance(found, list) else [])
                  if isinstance(e, dict) and is_id(e.get("id"))]
        result = {"events": events[:limit],
                  "more": len(events) > limit or bool(data.get("@odata.nextLink"))}
        return mc.error("result_too_large") if _too_large(result) else result

    async def calendar_get_event(self, event_id: str, start: int = 0) -> dict[str, Any]:
        try:
            path = f"/me/events/{segment(event_id, 'event_id')}"
            start = mc.check_int(start, "start", 0, START_MAX)
        except mc.ArgumentError as exc:
            return exc.as_error()
        try:
            event = await self.client.read(path, params={"$select": GET_FIELDS}, headers=PREFER)
        except GraphError as exc:
            return mc.error(exc.code)
        body_node = event.get("body")
        raw = body_node.get("content") if isinstance(body_node, dict) else ""
        body = _shown_text(raw if isinstance(raw, str) else "", _BIG, lines=True)
        if start and start >= len(body):
            return mc.error("invalid_argument", argument="start", rule="must be below body_chars")
        attendees = []
        for node in event.get("attendees") or []:
            if not isinstance(node, dict):
                continue
            status = node.get("status")
            response = status.get("response") if isinstance(status, dict) else None
            kind = node.get("type")
            attendees.append({**_address_of(node),
                              "type": kind if kind in cc.ATTENDEE_TYPES else "required",
                              "response": response if response in cc.RESPONSES else "none"})
        end = start + cc.READ_PART
        result = {**_summary({**event, "id": event_id}), "attendees": attendees,
                  "is_organizer": event.get("isOrganizer") is True,
                  "body": body[start:end], "body_chars": len(body), "body_start": start,
                  "next_start": end if end < len(body) else None}
        return mc.error("result_too_large") if _too_large(result) else result

    async def calendar_find_free_time(self, attendees: list[str], start: str, end: str,
                                      duration_minutes: int, limit: int = 5) -> dict[str, Any]:
        try:
            people = mc.check_addresses(attendees, "attendees", required=True)
            if len(people) > cc.MAX_ATTENDEES:
                raise mc.ArgumentError("attendees", f"at most {cc.MAX_ATTENDEES}")
            begin, finish = cc.window(start, end, self.days)
            minutes = mc.check_int(duration_minutes, "duration_minutes", cc.DURATION_MIN,
                                   cc.DURATION_MAX)
            limit = mc.check_int(limit, "limit", 1, cc.FIND_LIMIT_MAX)
        except mc.ArgumentError as exc:
            return exc.as_error()
        try:
            data = await self.client.read("/me/findMeetingTimes", method="POST", headers=PREFER,
                                          body={
                "attendees": _attendee_nodes(people),
                "timeConstraint": {"activityDomain": "work", "timeSlots": [{
                    "start": _graph_time(cc.utc_text(begin)),
                    "end": _graph_time(cc.utc_text(finish))}]},
                "meetingDuration": f"PT{minutes}M", "maxCandidates": limit,
                "returnSuggestionReasons": False})
        except GraphError as exc:
            return mc.error(exc.code)
        slots = []
        for item in data.get("meetingTimeSuggestions") or []:
            slot = item.get("meetingTimeSlot") if isinstance(item, dict) else None
            if not isinstance(slot, dict):
                continue
            confidence = item.get("confidence")
            slots.append({"start": _time(slot.get("start")), "end": _time(slot.get("end")),
                          "confidence": confidence if isinstance(confidence, (int, float))
                          and not isinstance(confidence, bool) else None})
        result: dict[str, Any] = {"slots": slots[:limit]}
        reason = data.get("emptySuggestionsReason")
        if reason in cc.EMPTY_REASONS:
            result["empty_reason"] = reason
        return result

    # -- writes (propose only) --------------------------------------------
    async def _propose(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if cc.recheck(action, args, self.ctx.config):
            return mc.error("recipient_not_allowed")
        return await cf.propose(self.ctx.propose, connector_id=self.ctx.connector_id,
                                action=action, args=args)

    def _event_length(self, begin: Any, finish: Any) -> None:
        if finish <= begin:
            raise mc.ArgumentError("end", "must be after start")
        if finish - begin > timedelta(days=self.days):
            raise cc.WindowTooLong()

    async def calendar_create_event(self, subject: str, start: str, end: str,
                                    attendees: list[str] | None = None, location: str = "",
                                    body: str = "", online_meeting: bool = False,
                                    ) -> dict[str, Any]:
        try:
            subject = mc.check_subject(subject)
            begin = cc.parse_time(start, "start")
            finish = cc.parse_time(end, "end")
            self._event_length(begin, finish)
            people = mc.check_addresses(attendees, "attendees", required=False)
            if len(people) > cc.MAX_ATTENDEES:
                raise mc.ArgumentError("attendees", f"at most {cc.MAX_ATTENDEES}")
            location = cc.check_text(location, "location", cc.LOCATION_MAX)
            body = cc.check_text(body, "body", cc.BODY_MAX, lines=True)
            online = mc.check_bool(online_meeting, "online_meeting")
        except mc.ArgumentError as exc:
            return exc.as_error()
        return await self._propose(cc.CREATE, {
            "account": await self._account(), "subject": subject,
            "start": cc.utc_text(begin), "end": cc.utc_text(finish), "attendees": people,
            "location": location, "body": body, "online_meeting": online})

    async def _account(self) -> str:
        return await account_label(self.ctx.sign_in_key, self.ctx.owner)

    async def _organized(self, event_id: str) -> dict[str, Any]:
        """The event as the proposal reads it: ``{path, etag, state}`` or a
        refusal (``{"error": ...}``)."""
        path = f"/me/events/{segment(event_id, 'event_id')}"
        try:
            event = await self.client.read(path, params={"$select": STATE_FIELDS},
                                           headers=PREFER)
        except GraphError as exc:
            return mc.error(exc.code)
        if event.get("isOrganizer") is not True:
            return mc.error("not_organizer")
        if event.get("isCancelled") is True:
            return mc.error("invalid_argument", argument="event_id",
                            rule="the meeting is cancelled")
        state = event_state(event)
        etag = _etag(event)
        if state is None or etag is None:
            return mc.error("invalid_argument", argument="event_id",
                            rule="this meeting cannot be shown on a card")
        return {"path": path, "etag": etag, "state": state}

    async def calendar_update_event(
        self, event_id: str, subject: str | None = None, start: str | None = None,
        end: str | None = None, location: str | None = None, body: str | None = None,
        add_attendees: list[str] | None = None, remove_attendees: list[str] | None = None,
    ) -> dict[str, Any]:
        try:
            segment(event_id, "event_id")
            if subject is not None:
                subject = mc.check_subject(subject)
            begin = cc.parse_time(start, "start") if start is not None else None
            finish = cc.parse_time(end, "end") if end is not None else None
            if location is not None:
                location = cc.check_text(location, "location", cc.LOCATION_MAX)
            if body is not None:
                body = cc.check_text(body, "body", cc.BODY_MAX, lines=True)
            added = mc.check_addresses(add_attendees, "add_attendees", required=False)
            removed = mc.check_addresses(remove_attendees, "remove_attendees", required=False)
            if len(added) > cc.MAX_ATTENDEES:
                raise mc.ArgumentError("add_attendees", f"at most {cc.MAX_ATTENDEES}")
        except mc.ArgumentError as exc:
            return exc.as_error()
        read = await self._organized(event_id)
        if "error" in read:
            return read
        before = read["state"]
        after = dict(before)
        if subject is not None:
            after["subject"] = subject
        if location is not None:
            after["location"] = location
        if begin is not None:
            after["start"] = cc.utc_text(begin)
        if finish is not None:
            after["end"] = cc.utc_text(finish)
        try:
            after["attendees"], after["types"] = attendees_after(
                before["attendees"], before["types"], added, removed)
            self._event_length(cc.parse_time(after["start"], "start"),
                               cc.parse_time(after["end"], "end"))
        except mc.ArgumentError as exc:
            return exc.as_error()
        args = {"account": await self._account(), "event_id": event_id, "etag": read["etag"],
                "before": before, "after": after, "body": body}
        if not cc.changes(args):
            return mc.error("invalid_argument", argument="event_id",
                            rule="the request changes nothing")
        return await self._propose(cc.UPDATE, args)

    async def calendar_cancel_event(self, event_id: str, comment: str = "") -> dict[str, Any]:
        try:
            segment(event_id, "event_id")
            comment = cc.check_text(comment, "comment", cc.COMMENT_MAX, lines=True)
        except mc.ArgumentError as exc:
            return exc.as_error()
        read = await self._organized(event_id)
        if "error" in read:
            return read
        state = read["state"]
        return await self._propose(cc.CANCEL, {
            "account": await self._account(), "event_id": event_id, "etag": read["etag"],
            "subject": state["subject"], "start": state["start"], "end": state["end"],
            "attendees": state["attendees"], "comment": comment})


def event_state(event: dict[str, Any]) -> dict[str, Any] | None:
    """What the card shows of an event and an update compares: subject,
    start, end, location (all shown text), the attendees' addresses and their
    types; None when a time, an address or a type cannot be read."""
    start, end = _time(event.get("start")), _time(event.get("end"))
    read = _attendees(event)
    if start is None or end is None or read is None:
        return None
    return {"subject": _shown_text(event.get("subject"), mc.SUBJECT_MAX), "start": start,
            "end": end, "location": _location(event), "attendees": read[0], "types": read[1]}


def attendees_after(current: list[str], types: list[str], added: list[str],
                    removed: list[str]) -> tuple[list[str], list[str]]:
    """``current`` (with its ``types``) without ``removed`` (each must be an
    attendee) and with ``added`` (repeats dropped, case-insensitive): an
    attendee who stays keeps its type, a new one is ``required``."""
    folded = {a.lower() for a in current}
    for address in removed:
        if address.lower() not in folded:
            raise mc.ArgumentError("remove_attendees", "names someone who is not an attendee")
    gone = {a.lower() for a in removed}
    kept = [(a, t) for a, t in zip(current, types, strict=True) if a.lower() not in gone]
    seen = {a.lower() for a, _t in kept}
    for address in added:
        if address.lower() not in seen:
            seen.add(address.lower())
            kept.append((address, "required"))
    if len(kept) > max(len(current), cc.MAX_ATTENDEES):
        raise mc.ArgumentError("add_attendees", f"at most {cc.MAX_ATTENDEES} attendees")
    return [a for a, _t in kept], [t for _a, t in kept]


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
_DESCRIPTIONS = {
    cc.LIST: ("List the user's calendar events between start and end (at most the "
              "connector's window, in days); limit 1-100. Answers ids, subjects, times in UTC, "
              "locations, organizers and how many attendees."),
    cc.GET: ("Read one event by the id calendar_list_events gave: attendees with their "
             "responses, whether the user organizes it, and the description in parts of "
             "20,000 characters from start (next_start: the next part, null at the end)."),
    cc.FIND: ("Find times when the given attendees (addresses, at most 20) and the user are "
              "free between start and end, for a meeting of duration_minutes (15-480); "
              "limit 1-20 suggestions."),
    cc.CREATE: ("Prepare a new meeting (subject, start, end, optional attendees, location, "
                "description as plain text, online_meeting)."),
    cc.UPDATE: ("Prepare a change of a meeting the user organizes, by its id: give only what "
                "changes (subject, start, end, location, body, add_attendees, "
                "remove_attendees)."),
    cc.CANCEL: ("Prepare the cancellation of a meeting the user organizes, by its id, with "
                "an optional comment to the attendees."),
}


def _tool(method: Any, name: str) -> Tool:
    text = f"{_DESCRIPTIONS[name]} {cc.TIME_NOTE} {cc.DATA_NOTE}"
    if name in cc.WRITE_TOOLS:
        text += " " + cc.WRITE_NOTE
    return Tool(method, name=name, description=text, takes_ctx=False)


def toolset_for(client: GraphClient, ctx: Any) -> FunctionToolset:
    tools = CalendarTools(client, ctx)
    names = list(cc.READ_TOOLS)
    if ctx.config.get("allow_write") is True:
        names += list(cc.WRITE_TOOLS)
    return FunctionToolset([_tool(getattr(tools, n), n) for n in names])


def build_toolset(ctx: Any) -> FunctionToolset:
    """The entry's toolset for one turn; its Graph client closes with the
    turn."""
    client = GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    ctx.on_close(client.aclose)
    return toolset_for(client, ctx)


# ---------------------------------------------------------------------------
# The executor (one confirmed request, sent once)
# ---------------------------------------------------------------------------
def _patch_of(args: dict[str, Any]) -> dict[str, Any]:
    after = args["after"]
    patch: dict[str, Any] = {}
    changed = cc.changes(args)
    if "subject" in changed:
        patch["subject"] = after["subject"]
    if "start" in changed:
        patch["start"] = _graph_time(after["start"])
    if "end" in changed:
        patch["end"] = _graph_time(after["end"])
    if "location" in changed:
        patch["location"] = {"displayName": after["location"]}
    if "attendees" in changed:
        patch["attendees"] = _attendee_nodes(after["attendees"],
                                             cc.attendee_types(after))
    if "body" in changed:
        patch["body"] = {"contentType": "Text", "content": args["body"]}
    return patch


def plan(action: str, args: dict[str, Any]) -> dict[str, Any]:
    """What the executor sends, built and checked from the stored arguments
    BEFORE anything is sent: ``{path, body, etag}``. ``ValueError`` (also
    for a ``KeyError``/``TypeError`` of a malformed row) when the arguments
    are not of the contract's shape: "not sent"."""
    try:
        if action == cc.CREATE:
            event: dict[str, Any] = {
                "subject": mc.check_subject(args["subject"]),
                "body": {"contentType": "Text", "content": _text_arg(args["body"])},
                "start": _graph_time(_utc_arg(args["start"])),
                "end": _graph_time(_utc_arg(args["end"])),
                "attendees": _attendee_nodes(cc.reached(action, args)),
                "isOnlineMeeting": args["online_meeting"] is True,
            }
            if _text_arg(args["location"]):
                event["location"] = {"displayName": args["location"]}
            if args["online_meeting"] is True:
                event["onlineMeetingProvider"] = "teamsForBusiness"
            return {"path": "/me/events", "body": event, "etag": None}
        path = f"/me/events/{segment(args['event_id'], 'event_id')}"
        etag = args.get("etag")
        if not isinstance(etag, str) or not cc.ETAG_RE.fullmatch(etag):
            raise ValueError("etag")
        if action == cc.UPDATE:
            cc.reached(action, args)
            body = _patch_of(args)
            for key in ("start", "end"):
                if key in body:
                    _utc_arg(args["after"][key])
        else:
            body = {"comment": _text_arg(args["comment"])}
        return {"path": path, "body": body, "etag": etag}
    except (mc.ArgumentError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("shape") from exc


def _text_arg(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("text")
    return value


def _utc_arg(value: Any) -> str:
    if not cc.is_utc_text(value):
        raise ValueError("time")
    return value


async def _run(client: GraphClient, action: str, sent: dict[str, Any]) -> dict[str, Any]:
    """Send what :func:`plan` built, once; anything raised here reaches the
    caller (a :class:`GraphError` is mapped by its ``sent``, anything else
    is the mechanism's unknown)."""
    if action == cc.CREATE:
        await client.write("POST", sent["path"], body=sent["body"], expect=(201,))
        return {"outcome": "created"}
    if action == cc.UPDATE:
        try:
            await client.write("PATCH", sent["path"], body=sent["body"],
                               headers={"If-Match": sent["etag"]}, expect=(200,))
        except GraphError as exc:
            if exc.status == 412:
                return {"outcome": "event_changed"}
            raise
        return {"outcome": "updated"}
    # Read again right before the cancel (own short budget, no retry: a slow
    # Graph is "not sent", never unknown).
    now = await client.read_before_send(sent["path"], params={"$select": STATE_FIELDS},
                                        headers=PREFER)
    if _etag(now) != sent["etag"] or now.get("isCancelled") is True:
        return {"outcome": "event_changed"}
    await client.write("POST", f"{sent['path']}/cancel", body=sent["body"], expect=(202,))
    return {"outcome": "cancelled"}


async def execute(action: str, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Carry out one confirmed request (``confirmations.ExecuteContext``) as
    the deciding user, once; the outcome code."""
    from agents.connectors.types import TYPES

    if action not in cc.WRITE_TOOLS or ctx.config.get("allow_write") is not True:
        return {"outcome": "not_allowed"}
    refused = cc.recheck(action, args, ctx.config)
    if refused:
        return {"outcome": refused}
    # The deciding user's token key and the entry's sign-in key, as the
    # mechanism read them (ExecuteContext); no owner means no token.
    try:
        sent = plan(action, args)
    except ValueError:
        return {"outcome": "not_allowed"}
    key = getattr(ctx, "sign_in_key", None) or TYPES[TYPE_NAME].sign_in_key(ctx.config)
    owner = getattr(ctx, "owner", None)
    if await lacks_write_consent(key, owner, ("Calendars.ReadWrite",)):
        return {"outcome": "sign_in_required"}
    client = GraphClient.for_user(key, owner)
    try:
        return await _run(client, action, sent)
    except OAuthAuthorizationRequired:
        return {"outcome": "sign_in_required"}
    except GraphError as exc:
        return {"outcome": outcome_of(exc)}
    finally:
        await client.aclose()


__all__ = ["CalendarTools", "attendees_after", "build_toolset", "event_state", "execute",
           "plan", "toolset_for"]
