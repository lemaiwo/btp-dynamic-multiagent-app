"""The connector type ``teams``, its READ side: the signed-in user's Microsoft
Teams over Microsoft Graph, as ``agents/connectors/teams_contract.py`` says
(tool names, argument rules, refusal codes, the activity lines). The
proposals (post, reply, chat message) and their executor are
``graph_teams_send.py``; nothing here writes.

**Tools** (:func:`toolset_for`): always ``teams_list_teams()`` (``GET
/me/joinedTeams``) and ``teams_list_channels(team_id)`` (``GET
/teams/{id}/channels``); with ``allow_channel_read`` (absent reads as on)
``teams_read_channel`` and ``teams_read_replies`` (``GET
.../channels/{c}/messages[/{m}/replies]?$top=limit``); with ``allow_chats``
``teams_list_chats`` (``GET /me/chats?$expand=members``) and
``teams_read_chat`` (``GET /chats/{id}/messages``). The two lists of teams
and channels follow Graph's next links themselves (at most
:data:`MAX_LIST_PAGES` pages, then ``more: true``); the message and chat
lists answer one page and a ``next_cursor``.

**Cursors** (:class:`Cursors`): Graph's ``@odata.nextLink`` never reaches the
model. A page that has one answers ``next_cursor`` ``c<n>``, kept in the
toolset (one turn) with the tool and the ids it was read for, at most
:data:`MAX_CURSORS` (the oldest dropped). A cursor this turn did not give, or
given for another tool or other ids, is ``invalid_argument`` (``cursor``,
"not a cursor of this turn"); a next link that is not below Graph's base is
``provider_error`` for the whole call (``graph_http.is_next_link``).

**Pins.** With ``teams`` set, a ``team_id`` outside it is ``team_not_allowed``
before anything is sent, and ``teams_list_teams`` lists only the pinned teams
(the rest counted in ``filtered_out``). Chats are not pinned.

**Teams text is data** (message bodies, names, topics, descriptions): through
``bitbucket_tools._shown_text`` (no control, format or separator characters),
HTML through ``html_text.html_text`` in a worker thread (mentions read as the
name, images and cards as nothing, scripts dropped), a message cut at
``teams_contract.SHOWN_TEXT_MAX`` characters with `` …[cut]``; system events
and deleted messages are skipped and counted. Every tool description ends
with ``teams_contract.DATA_NOTE``. A result over :data:`MAX_RESULT_CHARS` is
``result_too_large``, never cut. Nothing of Teams, no URL and no id reaches a
log line; refusals are the contract's fixed texts.

**Graph permissions** (delegated): ``Team.ReadBasic.All``,
``Channel.ReadBasic.All``, ``ChannelMessage.Read.All`` (tenant admin consent),
``Chat.Read``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from typing import Any
from urllib.parse import quote

from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from agents.bitbucket_tools import _shown_text
from agents.connectors import teams_contract as tc
from agents.connectors.graph_http import GraphClient, GraphError, is_next_link
from agents.connectors.html_text import html_text
from agents.tool_results import result_chars

logger = logging.getLogger(__name__)

TYPE_NAME = "teams"
MAX_RESULT_CHARS = 60_000
MAX_CURSORS = 50
MAX_LIST_PAGES = 10
TEAM_FIELDS = "id,displayName,description"
CHANNEL_FIELDS = "id,displayName,description,membershipType"
MEMBERSHIPS = frozenset({"standard", "private", "shared"})
IMPORTANCES = frozenset({"normal", "high", "urgent"})
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,7})?Z")
_CHAT_TYPE = re.compile(r"[A-Za-z]{1,32}")
_BIG = 10_000_000


# ---------------------------------------------------------------------------
# Reading Graph's answers (all of it data written by others)
# ---------------------------------------------------------------------------
def shown(value: Any, limit: int) -> str:
    """One line of Teams text as the model gets it: filtered by character,
    then cut at ``limit`` with ``teams_contract.CUT_MARK``."""
    return tc.cut_text(_shown_text(value, _BIG), limit)


def _time(value: Any) -> str | None:
    return value if isinstance(value, str) and _ISO.fullmatch(value) else None


def path_segment(value: str) -> str:
    """An id already checked by the contract, as ONE path segment."""
    return quote(value, safe="")


def sender_name(node: Any) -> str:
    """The display name of a message's ``from`` (a user, an application or a
    device); "" when there is none."""
    if not isinstance(node, dict):
        return ""
    for key in ("user", "application", "device"):
        who = node.get(key)
        if isinstance(who, dict) and isinstance(who.get("displayName"), str):
            return shown(who["displayName"], tc.NAME_MAX)
    return ""


async def message_text(node: dict[str, Any]) -> str:
    """A message's body as plain text (HTML converted in a worker thread),
    filtered by character and cut at ``SHOWN_TEXT_MAX``."""
    body = node.get("body")
    content = body.get("content") if isinstance(body, dict) else None
    if not isinstance(content, str):
        return ""
    kind = body.get("contentType")
    if isinstance(kind, str) and kind.lower() == "html":
        content = await asyncio.to_thread(html_text, content)
    return tc.cut_text(_shown_text(content, _BIG, lines=True), tc.SHOWN_TEXT_MAX)


def is_shown_message(node: Any) -> bool:
    """A message a person wrote that still exists: ``messageType``
    ``message``, not deleted, an id of the contract's form."""
    return (isinstance(node, dict) and node.get("messageType") == "message"
            and not node.get("deletedDateTime") and tc.is_teams_id(node.get("id")))


async def message_view(node: Any) -> dict[str, Any] | None:
    """One message as a tool answers it (``Msg`` of the design), or None for
    one that is skipped (a system event, a deleted message, an id of another
    form)."""
    if not is_shown_message(node):
        return None
    attachments = node.get("attachments")
    importance = node.get("importance")
    view: dict[str, Any] = {
        "id": node["id"],
        "from": sender_name(node.get("from")),
        "created": _time(node.get("createdDateTime")),
        "text": await message_text(node),
        "attachments": len(attachments) if isinstance(attachments, list) else 0,
        "importance": importance if importance in IMPORTANCES else "normal",
    }
    replies = node.get("replies")
    if isinstance(replies, list):
        view["reply_count"] = len(replies)
    return view


def _team_view(node: dict[str, Any]) -> dict[str, Any]:
    return {"id": node["id"], "name": shown(node.get("displayName"), tc.NAME_MAX),
            "description": shown(node.get("description"), tc.DESCRIPTION_MAX)}


def _channel_view(node: dict[str, Any]) -> dict[str, Any]:
    membership = node.get("membershipType")
    return {"id": node["id"], "name": shown(node.get("displayName"), tc.NAME_MAX),
            "description": shown(node.get("description"), tc.DESCRIPTION_MAX),
            "membership": membership if membership in MEMBERSHIPS else None}


def _chat_view(node: dict[str, Any]) -> dict[str, Any]:
    members = node.get("members")
    members = [m for m in members if isinstance(m, dict)] if isinstance(members, list) else []
    names = [n for n in (shown(m.get("displayName"), tc.NAME_MAX) for m in members) if n]
    chat_type = node.get("chatType")
    return {
        "id": node["id"],
        "topic": shown(node.get("topic"), tc.NAME_MAX),
        "chat_type": (chat_type if isinstance(chat_type, str)
                      and _CHAT_TYPE.fullmatch(chat_type) else None),
        "members": names[:tc.LIST_MEMBERS_MAX],
        # Graph expands at most 25 members: 25 means "25 or more".
        "members_count": len(members),
        "last_updated": _time(node.get("lastUpdatedDateTime")),
    }


def _items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The objects of a page whose id is of the contract's form."""
    found = data.get("value")
    return [item for item in found if isinstance(item, dict) and tc.is_teams_id(item.get("id"))
            ] if isinstance(found, list) else []


def _too_large(result: dict[str, Any]) -> bool:
    return result_chars(result) > MAX_RESULT_CHARS


# ---------------------------------------------------------------------------
# Cursors of one turn
# ---------------------------------------------------------------------------
class Cursors:
    """``c<n>`` -> (the tool and ids a page was read for, Graph's next link),
    at most :data:`MAX_CURSORS`, the oldest dropped. Lives in one toolset,
    i.e. one turn."""

    def __init__(self) -> None:
        self._links: OrderedDict[str, tuple[tuple[str, ...], str]] = OrderedDict()
        self._count = 0

    def add(self, key: tuple[str, ...], link: str) -> str | None:
        """A new ``c<n>``; ``None`` once 9,999 were given in this turn (the
        cursor form has at most four digits): the page then has no next."""
        if self._count >= 9999:
            return None
        self._count += 1
        name = f"c{self._count}"
        self._links[name] = (key, link)
        while len(self._links) > MAX_CURSORS:
            self._links.popitem(last=False)
        return name

    def get(self, name: str, key: tuple[str, ...]) -> str | None:
        """The link of ``name`` when it was given for ``key``; else None."""
        held = self._links.get(name)
        return held[1] if held is not None and held[0] == key else None


def _bad_cursor() -> dict[str, Any]:
    return tc.error("invalid_argument", argument="cursor", rule=tc.CURSOR_RULE)


# ---------------------------------------------------------------------------
# The tools of one turn
# ---------------------------------------------------------------------------
class TeamsTools:
    """The read tools of one entry for one turn (``turn.TurnContext``)."""

    def __init__(self, client: GraphClient, ctx: Any) -> None:
        self.client = client
        self.ctx = ctx
        self.cursors = Cursors()

    def _pinned_out(self, team_id: str) -> bool:
        return not tc.team_allowed(team_id, self.ctx.config)

    async def _all_pages(self, path: str, params: dict[str, Any]
                         ) -> tuple[list[dict[str, Any]], bool]:
        """Every object of a list, following Graph's next links up to
        :data:`MAX_LIST_PAGES` pages; ``more`` when there was still one."""
        data = await self.client.read(path, params=params)
        items = _items(data)
        for _ in range(MAX_LIST_PAGES - 1):
            link = data.get("@odata.nextLink")
            if link is None:
                return items, False
            data = await self.client.next_page(link)
            items.extend(_items(data))
        return items, data.get("@odata.nextLink") is not None

    async def _page(self, key: tuple[str, ...], path: str, limit: int, cursor: str | None,
                    params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """One page: the first (``path``) or the one ``cursor`` names. None
        for a cursor this turn did not give for ``key``."""
        if cursor is not None:
            link = self.cursors.get(cursor, key)
            if link is None:
                return None
            return await self.client.next_page(link)
        return await self.client.read(path, params={**(params or {}), "$top": str(limit)})

    def _finish(self, key: tuple[str, ...], data: dict[str, Any],
                result: dict[str, Any]) -> dict[str, Any]:
        """``result`` with its ``next_cursor``, or the refusal: a next link off
        Graph, or a result over the cap (then no cursor is kept)."""
        link = data.get("@odata.nextLink")
        if link is not None and not is_next_link(link):
            logger.warning("teams: a next link was refused (%s)", key[0])
            return tc.error("provider_error")
        result["next_cursor"] = None
        if _too_large(result):
            return tc.error("result_too_large", hint=tc.SMALLER_LIMIT_HINT)
        if link is not None:
            result["next_cursor"] = self.cursors.add(key, link)
        return result

    async def _messages(self, key: tuple[str, ...], path: str, limit: int,
                        cursor: str | None) -> dict[str, Any]:
        try:
            data = await self._page(key, path, limit, cursor)
        except GraphError as exc:
            return tc.error(exc.code)
        if data is None:
            return _bad_cursor()
        found = data.get("value")
        shown_messages: list[dict[str, Any]] = []
        skipped = 0
        for node in found if isinstance(found, list) else []:
            view = await message_view(node)
            if view is None:
                skipped += 1
            else:
                shown_messages.append(view)
        return self._finish(key, data, {"messages": shown_messages, "skipped": skipped})

    # -- teams and channels -----------------------------------------------
    async def teams_list_teams(self) -> dict[str, Any]:
        try:
            found, more = await self._all_pages("/me/joinedTeams", {"$select": TEAM_FIELDS})
        except GraphError as exc:
            return tc.error(exc.code)
        teams = [_team_view(node) for node in found if not self._pinned_out(node["id"])]
        result: dict[str, Any] = {"teams": teams, "filtered_out": len(found) - len(teams)}
        if more:
            result["more"] = True
        return tc.error("result_too_large") if _too_large(result) else result

    async def teams_list_channels(self, team_id: str) -> dict[str, Any]:
        try:
            team_id = tc.check_team_id(team_id)
        except tc.ArgumentError as exc:
            return exc.as_error()
        if self._pinned_out(team_id):
            return tc.error("team_not_allowed")
        try:
            found, more = await self._all_pages(f"/teams/{path_segment(team_id)}/channels",
                                                {"$select": CHANNEL_FIELDS})
        except GraphError as exc:
            return tc.error(exc.code)
        result: dict[str, Any] = {"team_id": team_id,
                                  "channels": [_channel_view(node) for node in found]}
        if more:
            result["more"] = True
        return tc.error("result_too_large") if _too_large(result) else result

    # -- channel messages -------------------------------------------------
    async def teams_read_channel(self, team_id: str, channel_id: str,
                                 limit: int = tc.LIMIT_DEFAULT,
                                 cursor: str | None = None) -> dict[str, Any]:
        try:
            team_id = tc.check_team_id(team_id)
            channel_id = tc.check_channel_id(channel_id)
            limit = tc.check_limit(limit)
            cursor = tc.check_cursor(cursor)
        except tc.ArgumentError as exc:
            return exc.as_error()
        if self._pinned_out(team_id):
            return tc.error("team_not_allowed")
        path = f"/teams/{path_segment(team_id)}/channels/{path_segment(channel_id)}/messages"
        return await self._messages((tc.READ_CHANNEL, team_id, channel_id), path, limit, cursor)

    async def teams_read_replies(self, team_id: str, channel_id: str, message_id: str,
                                 limit: int = tc.LIMIT_DEFAULT,
                                 cursor: str | None = None) -> dict[str, Any]:
        try:
            team_id = tc.check_team_id(team_id)
            channel_id = tc.check_channel_id(channel_id)
            message_id = tc.check_message_id(message_id)
            limit = tc.check_limit(limit)
            cursor = tc.check_cursor(cursor)
        except tc.ArgumentError as exc:
            return exc.as_error()
        if self._pinned_out(team_id):
            return tc.error("team_not_allowed")
        path = (f"/teams/{path_segment(team_id)}/channels/{path_segment(channel_id)}"
                f"/messages/{path_segment(message_id)}/replies")
        return await self._messages((tc.READ_REPLIES, team_id, channel_id, message_id),
                                    path, limit, cursor)

    # -- chats ------------------------------------------------------------
    async def teams_list_chats(self, limit: int = tc.LIMIT_DEFAULT,
                               cursor: str | None = None) -> dict[str, Any]:
        try:
            limit = tc.check_limit(limit)
            cursor = tc.check_cursor(cursor)
        except tc.ArgumentError as exc:
            return exc.as_error()
        key = (tc.LIST_CHATS,)
        try:
            data = await self._page(key, "/me/chats", limit, cursor,
                                    params={"$expand": "members"})
        except GraphError as exc:
            return tc.error(exc.code)
        if data is None:
            return _bad_cursor()
        return self._finish(key, data, {"chats": [_chat_view(node) for node in _items(data)]})

    async def teams_read_chat(self, chat_id: str, limit: int = tc.LIMIT_DEFAULT,
                              cursor: str | None = None) -> dict[str, Any]:
        try:
            chat_id = tc.check_chat_id(chat_id)
            limit = tc.check_limit(limit)
            cursor = tc.check_cursor(cursor)
        except tc.ArgumentError as exc:
            return exc.as_error()
        return await self._messages((tc.READ_CHAT, chat_id),
                                    f"/chats/{path_segment(chat_id)}/messages", limit, cursor)


# ---------------------------------------------------------------------------
# The toolset
# ---------------------------------------------------------------------------
_PAGING = ("limit 1-50 (default 20); a page with more answers next_cursor: pass it as cursor, "
           "with the same other arguments, to read the next page (a cursor works only in this "
           "answer's turn). A page too large to pass on is refused as result_too_large: "
           "retry with a smaller limit.")
_MESSAGES = ("Each message: id, from, created, text (at most 4,000 characters, cut marked), "
             "attachments (a count) and importance; system events and deleted messages are "
             "skipped and counted in skipped.")
DESCRIPTIONS = {
    tc.LIST_TEAMS: ("List the Microsoft Teams teams the user is a member of: id, name and a short "
                    "description. Use a team's id with teams_list_channels."),
    tc.LIST_CHANNELS: ("List the channels of a team by its team_id: id, name, a short "
                       "description and the membership (standard, private or shared)."),
    tc.READ_CHANNEL: ("Read the newest messages of a channel (team_id, channel_id), newest "
                      "first, without their replies; read a message's replies with "
                      "teams_read_replies. " + _MESSAGES + " " + _PAGING),
    tc.READ_REPLIES: ("Read the replies to one channel message (team_id, channel_id, "
                      "message_id). " + _MESSAGES + " " + _PAGING),
    tc.LIST_CHATS: ("List the user's chats: id, topic (empty for a chat without one), "
                    "chat_type, up to 10 member names, members_count (25 means 25 or more) and "
                    "when it was last updated. " + _PAGING),
    tc.READ_CHAT: ("Read the newest messages of a chat by its chat_id. " + _MESSAGES + " "
                   + _PAGING),
}


def _tool(method: Any, name: str) -> Tool:
    return Tool(method, name=name, description=DESCRIPTIONS[name] + " " + tc.DATA_NOTE,
                takes_ctx=False)


def read_tool_names(config: Any) -> tuple[str, ...]:
    """The read tools an entry registers (the proposals are
    ``graph_teams_send``'s): see the module."""
    names = list(tc.BASE_TOOLS)
    if tc.channel_reads(config):
        names.extend(tc.CHANNEL_READ_TOOLS)
    if isinstance(config, dict) and config.get("allow_chats") is True:
        names.extend(tc.CHAT_READ_TOOLS)
    return tuple(names)


def toolset_for(client: GraphClient, ctx: Any) -> FunctionToolset:
    tools = TeamsTools(client, ctx)
    return FunctionToolset([_tool(getattr(tools, n), n) for n in read_tool_names(ctx.config)])


def build_toolset(ctx: Any) -> FunctionToolset:
    """The entry's toolset for one turn; its Graph client closes with the
    turn."""
    from agents.connectors.graph_teams_send import proposal_tools  # it imports this module

    client = GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    ctx.on_close(client.aclose)
    toolset = toolset_for(client, ctx)
    for tool in proposal_tools(client, ctx):  # the posts, by switch
        toolset.add_tool(tool)
    return toolset


__all__ = [
    "Cursors", "DESCRIPTIONS", "MAX_CURSORS", "MAX_LIST_PAGES", "MAX_RESULT_CHARS",
    "TeamsTools", "build_toolset", "is_shown_message", "message_text", "message_view",
    "path_segment", "read_tool_names", "sender_name", "shown", "toolset_for",
]
