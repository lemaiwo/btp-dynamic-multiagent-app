"""The connector type ``teams``, its POSTING side: the three proposal tools and
the executor, as ``agents/connectors/teams_contract.py`` says (tool names,
stored arguments, the card, ``recheck``). The reads are ``graph_teams.py``,
whose ``build_toolset`` adds the tools of :func:`proposal_tools`.

**What only proposes** (registered by ``teams_contract.actions_for``):
``teams_post_message(team_id, channel_id, text)`` with ``allow_channel_post``;
``teams_reply_message(team_id, channel_id, message_id, text)`` with
``allow_channel_post`` AND ``allow_channel_read`` (the parent message is read
for the card); ``teams_send_chat_message(chat_id, text)`` with ``allow_chats``
AND ``allow_chat_send``. The model gives ids and the text only; the server
reads what the card shows and stores it with them: the team's and channel's
names (``GET /teams/{t}?$select=displayName``, ``GET
/teams/{t}/channels/{c}?$select=displayName``), the parent message's sender,
time and a one-line preview (``GET .../messages/{m}``; a system event or a
deleted message is ``invalid_argument``), the chat's topic, type and members
(``GET /chats/{id}?$select=id,topic,chatType``, ``GET /chats/{id}/members``
following Graph's next links until :data:`teams_contract.MEMBERS_CAP` members
are read, which the card shows as "100 or more"). Names are filtered by
character and cut to the contract's sizes here, so the card renders at the
click whatever Graph answered. Then ``confirmations.propose``: nothing is
posted in the turn. A team outside the ``teams`` pins is ``team_not_allowed``
before anything is read.

**What a click sends** (:func:`execute`, the STORED arguments, ONCE): the
action must still be in ``actions_for(config)`` and ``recheck`` pass (pins,
switches, ids, the text rule: else ``not_allowed``); a stored sign-in that
lacks ``ChannelMessage.Send`` (post, reply) or ``ChatMessage.Send`` (chat) is
``sign_in_required`` before anything is sent (``graph_http
.lacks_write_consent``); then ONE ``POST`` of ``{"body": {"contentType":
"text", "content": <text>}}`` (plain text: no HTML built from model text, no
mentions, no attachments) to ``/teams/{t}/channels/{c}/messages``,
``.../messages/{m}/replies`` or ``/chats/{id}/messages``. 201 is ``posted``
(channel) or ``sent`` (chat). A 4xx Graph refused is not sent (``forbidden``,
``not_found``, ``throttled``, ``provider_error``; a 429 is never repeated);
a 5xx, a 3xx, another 2xx, an unreadable answer, a timeout or a lost
connection after the request left is ``outcome_unknown`` (Graph has no
idempotency key for a post, so nothing is ever repeated); a connection never
made is ``provider_error``.

**Graph permissions** (delegated): ``Team.ReadBasic.All``,
``Channel.ReadBasic.All``, ``ChannelMessage.Read.All`` (the parent of a reply),
``Chat.Read`` (the chat and its members), ``ChannelMessage.Send``,
``ChatMessage.Send``.

Nothing of Teams, no text, no name, no id and no URL reaches a log line;
refusals are the contract's fixed texts.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic_ai import Tool

from agents.connectors import confirmations as cf
from agents.connectors import graph_teams as gt
from agents.connectors import teams_contract as tc
from agents.connectors.calendar_contract import card_time
from agents.connectors.graph_http import (
    GraphClient,
    GraphError,
    account_label,
    lacks_write_consent,
    outcome_of,
)
from agents.oauth2 import OAuthAuthorizationRequired

TYPE_NAME = "teams"
CREATED_STATUS = (201,)
MAX_MEMBER_PAGES = 10
UNKNOWN_TIME = "an unknown time"
UNKNOWN_SENDER = "Unknown sender"
NO_TEXT = "(no text)"
NAME_FIELDS = "displayName"
CHAT_FIELDS = "id,topic,chatType"
_ISO = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d{1,7})?Z")
_CHAT_TYPE = re.compile(r"[A-Za-z]{1,32}")
# The scope each action's POST needs (a sign-in made before the switch was on
# lacks it).
WRITE_SCOPES = {tc.POST: ("ChannelMessage.Send",), tc.REPLY: ("ChannelMessage.Send",),
                tc.SEND_CHAT: ("ChatMessage.Send",)}
SUCCESS = {tc.POST: "posted", tc.REPLY: "posted", tc.SEND_CHAT: "sent"}


def _seg(value: str) -> str:
    return gt.path_segment(value)


def card_created(value: Any) -> str:
    """Graph's UTC time of a message as the card shows it (to the second,
    ``calendar_contract.card_time``); :data:`UNKNOWN_TIME` for any other form."""
    match = _ISO.fullmatch(value) if isinstance(value, str) else None
    return card_time(match.group(1) + "Z") if match else UNKNOWN_TIME


async def parent_preview(node: dict[str, Any]) -> str:
    """A parent message's text on one line, cut to
    ``teams_contract.PARENT_PREVIEW_MAX``."""
    text = " ".join((await gt.message_text(node)).split())
    return tc.cut_text(text, tc.PARENT_PREVIEW_MAX) if text else NO_TEXT


def _channel_path(team_id: str, channel_id: str) -> str:
    return f"/teams/{_seg(team_id)}/channels/{_seg(channel_id)}"


def post_path(action: str, args: dict[str, Any]) -> str:
    """Where the POST of a stored request goes (ids checked by ``recheck``)."""
    if action == tc.SEND_CHAT:
        return f"/chats/{_seg(args['chat_id'])}/messages"
    path = _channel_path(args["team_id"], args["channel_id"]) + "/messages"
    if action == tc.REPLY:
        path += f"/{_seg(args['message_id'])}/replies"
    return path


# ---------------------------------------------------------------------------
# The proposal tools of one turn
# ---------------------------------------------------------------------------
class TeamsSendTools:
    """The proposal tools of one entry for one turn (``turn.TurnContext``)."""

    def __init__(self, client: GraphClient, ctx: Any) -> None:
        self.client = client
        self.ctx = ctx

    async def _account(self) -> str:
        return await account_label(self.ctx.sign_in_key, self.ctx.owner)

    async def _propose(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        # The pins were checked before any read; what is left is a switch of
        # the turn's configuration (or arguments off the contract).
        if tc.recheck(action, args, self.ctx.config):
            return tc.error("forbidden")
        return await cf.propose(self.ctx.propose, connector_id=self.ctx.connector_id,
                                action=action, args=args)

    def _allowed(self, action: str) -> bool:
        return action in tc.actions_for(self.ctx.config)

    async def _names(self, team_id: str, channel_id: str) -> dict[str, str]:
        """The team's and channel's names as Graph answers them (raises
        ``GraphError``)."""
        team = await self.client.read(f"/teams/{_seg(team_id)}",
                                      params={"$select": NAME_FIELDS})
        channel = await self.client.read(_channel_path(team_id, channel_id),
                                         params={"$select": NAME_FIELDS})
        return {"team_name": gt.shown(team.get("displayName"), tc.NAME_MAX),
                "channel_name": gt.shown(channel.get("displayName"), tc.NAME_MAX)}

    async def teams_post_message(self, team_id: str, channel_id: str,
                                 text: str) -> dict[str, Any]:
        try:
            team_id = tc.check_team_id(team_id)
            channel_id = tc.check_channel_id(channel_id)
            text = tc.check_text(text)
        except tc.ArgumentError as exc:
            return exc.as_error()
        if not self._allowed(tc.POST):
            return tc.error("forbidden")
        if not tc.team_allowed(team_id, self.ctx.config):
            return tc.error("team_not_allowed")
        try:
            names = await self._names(team_id, channel_id)
        except GraphError as exc:
            return tc.error(exc.code)
        return await self._propose(tc.POST, {
            "account": await self._account(), "team_id": team_id,
            "team_name": names["team_name"], "channel_id": channel_id,
            "channel_name": names["channel_name"], "text": text})

    async def teams_reply_message(self, team_id: str, channel_id: str, message_id: str,
                                  text: str) -> dict[str, Any]:
        try:
            team_id = tc.check_team_id(team_id)
            channel_id = tc.check_channel_id(channel_id)
            message_id = tc.check_message_id(message_id)
            text = tc.check_text(text)
        except tc.ArgumentError as exc:
            return exc.as_error()
        if not self._allowed(tc.REPLY):
            return tc.error("forbidden")
        if not tc.team_allowed(team_id, self.ctx.config):
            return tc.error("team_not_allowed")
        try:
            names = await self._names(team_id, channel_id)
            node = await self.client.read(
                _channel_path(team_id, channel_id) + f"/messages/{_seg(message_id)}")
        except GraphError as exc:
            return tc.error(exc.code)
        if node.get("id") != message_id:
            # The card shows the parent it reads: an answer for another
            # message (or none) is not the message the reply goes to.
            return tc.error("provider_error")
        if not gt.is_shown_message(node):
            return tc.error("invalid_argument", argument="message_id",
                            rule="not a message a person wrote that can be replied to")
        return await self._propose(tc.REPLY, {
            "account": await self._account(), "team_id": team_id,
            "team_name": names["team_name"], "channel_id": channel_id,
            "channel_name": names["channel_name"], "message_id": message_id,
            "parent_from": gt.sender_name(node.get("from")) or UNKNOWN_SENDER,
            "parent_created": card_created(node.get("createdDateTime")),
            "parent_preview": await parent_preview(node), "text": text})

    async def _members(self, chat_id: str) -> tuple[list[str], int]:
        """Up to :data:`teams_contract.CARD_MEMBERS_MAX` member names and the
        member count, at most ``MEMBERS_CAP`` ("that many or more": reading
        stops there, so a chat of exactly 100 members is also shown as "100 or
        more"). Raises
        ``GraphError`` (a next link off Graph, or a list that does not end
        within :data:`MAX_MEMBER_PAGES` pages, is ``provider_error``)."""
        data = await self.client.read(f"/chats/{_seg(chat_id)}/members")
        found: list[dict[str, Any]] = []
        pages = 1
        while True:
            value = data.get("value")
            if isinstance(value, list):
                found.extend(m for m in value if isinstance(m, dict))
            link = data.get("@odata.nextLink")
            if link is None or len(found) >= tc.MEMBERS_CAP:
                break
            if pages >= MAX_MEMBER_PAGES:
                raise GraphError("provider_error")
            data = await self.client.next_page(link)
            pages += 1
        names = [n for n in (gt.shown(m.get("displayName"), tc.NAME_MAX) for m in found) if n]
        return names[:tc.CARD_MEMBERS_MAX], min(len(found), tc.MEMBERS_CAP)

    async def teams_send_chat_message(self, chat_id: str, text: str) -> dict[str, Any]:
        try:
            chat_id = tc.check_chat_id(chat_id)
            text = tc.check_text(text)
        except tc.ArgumentError as exc:
            return exc.as_error()
        if not self._allowed(tc.SEND_CHAT):
            return tc.error("forbidden")
        try:
            chat = await self.client.read(f"/chats/{_seg(chat_id)}",
                                          params={"$select": CHAT_FIELDS})
            names, count = await self._members(chat_id)
        except GraphError as exc:
            return tc.error(exc.code)
        chat_type = chat.get("chatType")
        return await self._propose(tc.SEND_CHAT, {
            "account": await self._account(), "chat_id": chat_id,
            "chat_topic": gt.shown(chat.get("topic"), tc.NAME_MAX),
            "chat_type": (chat_type if isinstance(chat_type, str)
                          and _CHAT_TYPE.fullmatch(chat_type) else ""),
            "members": names, "members_count": count, "text": text})


DESCRIPTIONS = {
    tc.POST: ("Prepare a new message in a Teams channel (team_id, channel_id) with text as "
              "plain text, at most 8,000 characters (no formatting, no mentions). The card "
              "shows the team and channel as Teams names them."),
    tc.REPLY: ("Prepare a reply to a channel message (team_id, channel_id, message_id of a "
               "message read with teams_read_channel) with text as plain text, at most 8,000 "
               "characters. The card shows the message it answers."),
    tc.SEND_CHAT: ("Prepare a message in a chat by its chat_id (from teams_list_chats) with "
                   "text as plain text, at most 8,000 characters. The card shows the chat and "
                   "its members."),
}


def proposal_tools(client: GraphClient, ctx: Any) -> list[Tool]:
    """The proposal tools the entry's switches allow
    (``teams_contract.actions_for``), on the turn's Graph client."""
    tools = TeamsSendTools(client, ctx)
    return [Tool(getattr(tools, name), name=name, takes_ctx=False,
                 description=f"{DESCRIPTIONS[name]} {tc.DATA_NOTE} {tc.SEND_NOTE}")
            for name in tc.actions_for(ctx.config)]


# ---------------------------------------------------------------------------
# The executor (one confirmed request, sent once)
# ---------------------------------------------------------------------------
async def execute(action: str, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Post one confirmed request (``confirmations.ExecuteContext``) as the
    deciding user, once; the outcome code."""
    from agents.connectors.types import TYPES

    config = getattr(ctx, "config", None)
    if action not in tc.SEND_TOOLS or action not in tc.actions_for(config):
        return {"outcome": "not_allowed"}
    if tc.recheck(action, args, config):
        return {"outcome": "not_allowed"}
    key = getattr(ctx, "sign_in_key", None) or TYPES[TYPE_NAME].sign_in_key(config)
    owner = getattr(ctx, "owner", None)
    if await lacks_write_consent(key, owner, WRITE_SCOPES[action]):
        return {"outcome": "sign_in_required"}
    client = GraphClient.for_user(key, owner)
    try:
        await client.write("POST", post_path(action, args), expect=CREATED_STATUS,
                           body={"body": {"contentType": "text", "content": args["text"]}})
        return {"outcome": SUCCESS[action]}
    except OAuthAuthorizationRequired:
        return {"outcome": "sign_in_required"}
    except GraphError as exc:
        return {"outcome": outcome_of(exc)}
    finally:
        await client.aclose()


__all__ = ["DESCRIPTIONS", "MAX_MEMBER_PAGES", "TeamsSendTools", "UNKNOWN_SENDER",
           "UNKNOWN_TIME", "card_created", "execute", "parent_preview", "post_path",
           "proposal_tools"]
