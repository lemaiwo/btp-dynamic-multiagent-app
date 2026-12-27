"""The Teams contract of the connector library
(``agents/connectors/teams_contract.py``): names, argument rules, the card,
``recheck``, ``actions_for`` and the activity declarations. Pure: no Graph,
no database.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_teams_contract.py -q
"""

from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import mail_contract as mc  # noqa: E402
from agents.connectors import teams_contract as tc  # noqa: E402

TEAM = "00000000-0000-0000-0000-000000000001"
OTHER_TEAM = "00000000-0000-0000-0000-000000000002"
CHANNEL = "19:abc@thread.tacv2"
MESSAGE = "1712345678901"
CHAT = "19:def@thread.v2"
LONG = "x" * 20_000


def _config(**switches: Any) -> dict[str, Any]:
    base = {"tenant": "contoso.onmicrosoft.com",
            "client_id": "00000000-0000-0000-0000-000000000000"}
    base.update(switches)
    return base


def _post_args(**over: Any) -> dict[str, Any]:
    args = {"account": "user@example.com", "team_id": TEAM, "team_name": "Contoso Team",
            "channel_id": CHANNEL, "channel_name": "General", "text": "Hello team\nline two"}
    args.update(over)
    return args


def _reply_args(**over: Any) -> dict[str, Any]:
    args = _post_args(message_id=MESSAGE, parent_from="Alex Example",
                      parent_created="2026-12-24T09:00:00Z", parent_preview="The plan for Q1")
    args.update(over)
    return args


def _chat_args(**over: Any) -> dict[str, Any]:
    args = {"account": "user@example.com", "chat_id": CHAT, "chat_topic": "Release plan",
            "chat_type": "group", "members": ["Alex Example", "Sam Example", "Kim Example"],
            "members_count": 3, "text": "See you at ten"}
    args.update(over)
    return args


def _echoes(error: dict[str, Any], value: str) -> bool:
    return value in json.dumps(error)


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------
def test_tool_names_and_groups() -> None:
    assert tc.LIST_TEAMS == "teams_list_teams"
    assert tc.LIST_CHANNELS == "teams_list_channels"
    assert tc.READ_CHANNEL == "teams_read_channel"
    assert tc.READ_REPLIES == "teams_read_replies"
    assert tc.LIST_CHATS == "teams_list_chats"
    assert tc.READ_CHAT == "teams_read_chat"
    assert tc.POST == "teams_post_message"
    assert tc.REPLY == "teams_reply_message"
    assert tc.SEND_CHAT == "teams_send_chat_message"
    assert tc.READ_TOOLS == (tc.LIST_TEAMS, tc.LIST_CHANNELS, tc.READ_CHANNEL, tc.READ_REPLIES)
    assert tc.CHANNEL_READ_TOOLS == (tc.READ_CHANNEL, tc.READ_REPLIES)
    assert tc.CHAT_READ_TOOLS == (tc.LIST_CHATS, tc.READ_CHAT)
    assert tc.CHANNEL_SEND_TOOLS == (tc.POST, tc.REPLY)
    assert tc.CHAT_SEND_TOOLS == (tc.SEND_CHAT,)
    assert tc.SEND_TOOLS == (tc.POST, tc.REPLY, tc.SEND_CHAT)
    assert (tc.LIMIT_MAX, tc.TEXT_MAX, tc.SHOWN_TEXT_MAX) == (50, 8_000, 4_000)
    assert (tc.PARENT_PREVIEW_MAX, tc.MAX_TEAMS_PINS) == (200, 50)


# ---------------------------------------------------------------------------
# actions_for and tools_for: every switch combination
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("read,post,chats,chat_send",
                         list(itertools.product([True, False, None], [True, False],
                                                [True, False], [True, False])))
def test_actions_and_tools_for_every_switch(read: Any, post: bool, chats: bool,
                                            chat_send: bool) -> None:
    switches: dict[str, Any] = {"allow_channel_post": post, "allow_chats": chats,
                                "allow_chat_send": chat_send}
    if read is not None:  # None: the key is absent, read as the default true
        switches["allow_channel_read"] = read
    config = _config(**switches)
    reads = read is not False
    expected_actions: list[str] = []
    if post:
        expected_actions.append(tc.POST)
    if post and reads:
        expected_actions.append(tc.REPLY)
    if chats and chat_send:
        expected_actions.append(tc.SEND_CHAT)
    assert tc.actions_for(config) == tuple(expected_actions)

    tools = tc.tools_for(config)
    assert tools[:2] == (tc.LIST_TEAMS, tc.LIST_CHANNELS)
    assert (tc.READ_CHANNEL in tools) is reads
    assert (tc.READ_REPLIES in tools) is reads
    assert (tc.LIST_CHATS in tools) is chats
    assert (tc.READ_CHAT in tools) is chats
    for action in tc.SEND_TOOLS:
        assert (action in tools) is (action in expected_actions)


def test_switches_count_only_as_the_boolean_true() -> None:
    config = _config(allow_channel_read="true", allow_channel_post="true", allow_chats=1,
                     allow_chat_send="yes")
    # A non-boolean channel-read switch is not "true": reads are off.
    assert tc.actions_for(config) == ()
    assert tc.tools_for(config) == (tc.LIST_TEAMS, tc.LIST_CHANNELS)
    assert tc.actions_for({}) == ()
    assert tc.actions_for(None) == ()  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Argument rules
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("check,argument", [
    (tc.check_team_id, "team_id"), (tc.check_channel_id, "channel_id"),
    (tc.check_message_id, "message_id"), (tc.check_chat_id, "chat_id"),
])
def test_id_rules(check: Any, argument: str) -> None:
    for good in (TEAM, CHANNEL, MESSAGE, CHAT, "a:b@unq.gbl.spaces", "x=y_z.1-2"):
        if check is tc.check_chat_id and good == CHANNEL:
            continue  # a channel id is never a chat id (below)
        assert check(good) == good
    for bad in ("", "a/b", "a b", "a?b", "a#b", "a%2Fb", "é", "x" * 257, LONG, 5, None,
                ["a"], ".", "..", "....."):
        with pytest.raises(mc.ArgumentError) as info:
            check(bad)
        assert info.value.argument == argument
        assert info.value.rule == f"must be a {argument.replace('_id', '')} id"
        error = info.value.as_error()
        assert error["error"]["code"] == "invalid_argument"
        if isinstance(bad, str) and len(bad) > 3:  # shorter ones occur in the fixed text
            assert not _echoes(error, bad)


@pytest.mark.parametrize("value", ["19:abc@thread.tacv2", "19:abc@THREAD.TacV2",
                                   "a@thread.tacv2", "19:abc@thread.skype",
                                   "19:abc@Thread.Skype"])
def test_a_channel_id_is_no_chat_id(value: str) -> None:
    with pytest.raises(mc.ArgumentError) as info:
        tc.check_chat_id(value)
    assert (info.value.argument, info.value.rule) == ("chat_id", "must be a chat id")
    assert info.value.as_error()["error"]["code"] == "invalid_argument"
    assert tc.check_channel_id(value) == value
    assert tc.recheck(tc.SEND_CHAT, _chat_args(chat_id=value), POSTING) == "not_allowed"


@pytest.mark.parametrize("value", ["19:meeting_x@thread.v2", "19:a_b@unq.gbl.spaces",
                                   "19:abc@THREAD.V2"])
def test_group_meeting_and_one_to_one_chat_ids_pass(value: str) -> None:
    assert tc.check_chat_id(value) == value


def test_text_rule() -> None:
    assert tc.check_text("Hello\n\tthere") == "Hello\n\tthere"
    assert tc.check_text("x" * 8_000) == "x" * 8_000
    cases = [
        (5, "must be text"), (None, "must be text"),
        ("", "must not be empty"), ("  \n\t ", "must not be empty"),
        ("x" * 8_001, "at most 8000 characters"), (LONG, "at most 8000 characters"),
        ("a\rb", "no control characters other than line feed and tab"),
        ("a\x00b", "no control characters other than line feed and tab"),
        ("a\u200bb", "no control characters other than line feed and tab"),
        ("a\u2028b", "no control characters other than line feed and tab"),
        ("a\u202eb", "no control characters other than line feed and tab"),
        ("a\ud800b", "no control characters other than line feed and tab"),  # lone surrogate
    ]
    for value, rule in cases:
        with pytest.raises(mc.ArgumentError) as info:
            tc.check_text(value)
        assert (info.value.argument, info.value.rule) == ("text", rule)
        if isinstance(value, str) and value.strip():
            assert not _echoes(info.value.as_error(), value)


def test_limit_and_cursor_rules() -> None:
    assert tc.check_limit(1) == 1
    assert tc.check_limit(50) == 50
    for bad in (0, 51, -1, True, 2.0, "5", None):
        with pytest.raises(mc.ArgumentError) as info:
            tc.check_limit(bad)
        assert (info.value.argument, info.value.rule) == (
            "limit", "must be a whole number from 1 to 50")
    assert tc.check_cursor(None) is None
    assert tc.check_cursor("c1") == "c1"
    assert tc.check_cursor("c49") == "c49"
    for bad in ("", "c", "d1", "c1x", "https://graph.microsoft.com/v1.0/x", 1, LONG):
        with pytest.raises(mc.ArgumentError) as info:
            tc.check_cursor(bad)
        assert (info.value.argument, info.value.rule) == ("cursor", tc.CURSOR_RULE)
        if isinstance(bad, str) and len(bad) > 3:  # shorter ones occur in the fixed text
            assert not _echoes(info.value.as_error(), bad)


def test_team_allowed() -> None:
    assert tc.team_allowed(TEAM, _config())
    assert tc.team_allowed(TEAM, _config(teams=[]))
    assert tc.team_allowed(TEAM, _config(teams=[TEAM]))
    assert tc.team_allowed(TEAM.upper(), _config(teams=[TEAM]))
    assert not tc.team_allowed(OTHER_TEAM, _config(teams=[TEAM]))
    assert not tc.team_allowed(5, _config(teams=[TEAM]))  # type: ignore[arg-type]
    # A pin list of another shape fails closed.
    assert not tc.team_allowed(TEAM, _config(teams="all"))


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------
def test_error_texts() -> None:
    assert tc.error("team_not_allowed") == {"error": {
        "code": "team_not_allowed",
        "message": "This team is not available through this connector."}}
    assert "team_not_allowed" in tc.EXTRA_ERROR_CODES
    assert mc.EXTRA_ERROR_CODES <= tc.EXTRA_ERROR_CODES
    for code, text in mc.ERROR_MESSAGES.items():
        assert tc.ERROR_MESSAGES[code] == text
    assert tc.error("invalid_argument", argument="cursor", rule=tc.CURSOR_RULE)["error"] == {
        "code": "invalid_argument", "message": "An argument is not valid.",
        "argument": "cursor", "rule": "not a cursor of this turn"}
    # An unknown code is answered with the generic provider text.
    assert tc.error("whatever")["error"]["message"] == mc.ERROR_MESSAGES["provider_error"]


def test_cut_text() -> None:
    assert tc.cut_text("short", 10) == "short"
    cut = tc.cut_text("x" * 5_000, tc.SHOWN_TEXT_MAX)
    assert cut.endswith(" …[cut]")
    assert len(cut) == tc.SHOWN_TEXT_MAX


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------
def test_card_post() -> None:
    assert tc.card(tc.POST, _post_args()) == {
        "title": "Post in channel", "account": "user@example.com",
        "fields": [{"label": "Team", "value": "Contoso Team"},
                   {"label": "Channel", "value": "General"}],
        "body": "Hello team\nline two"}


def test_card_reply() -> None:
    assert tc.card(tc.REPLY, _reply_args()) == {
        "title": "Reply in channel", "account": "user@example.com",
        "fields": [{"label": "Team", "value": "Contoso Team"},
                   {"label": "Channel", "value": "General"},
                   {"label": "In reply to",
                    "value": "Alex Example, 2026-12-24T09:00:00Z: The plan for Q1"}],
        "body": "Hello team\nline two"}


def test_card_chat_with_topic() -> None:
    assert tc.card(tc.SEND_CHAT, _chat_args()) == {
        "title": "Send chat message", "account": "user@example.com",
        "fields": [{"label": "Chat", "value": "Release plan"},
                   {"label": "Members",
                    "value": "3 people: Alex Example, Sam Example, Kim Example"}],
        "body": "See you at ten"}


def test_card_chat_without_topic_names_three_members() -> None:
    names = ["A", "B", "C", "D", "E"]
    shown = tc.card(tc.SEND_CHAT, _chat_args(chat_topic="", members=names, members_count=5))
    assert shown["fields"] == [{"label": "Chat", "value": "Chat with A, B, C"},
                               {"label": "Members", "value": "5 people: A, B, C, D, E"}]
    lone = tc.card(tc.SEND_CHAT, _chat_args(chat_topic="", members=[], members_count=0))
    assert lone["fields"][0] == {"label": "Chat", "value": "Untitled chat"}
    assert lone["fields"][1] == {"label": "Members", "value": "0 people"}
    one = tc.card(tc.SEND_CHAT, _chat_args(chat_topic="", members=["A"], members_count=1))
    assert one["fields"] == [{"label": "Chat", "value": "Chat with A"},
                             {"label": "Members", "value": "1 person: A"}]


def test_card_members_at_the_cap() -> None:
    names = [f"Person {i}" for i in range(20)]
    shown = tc.card(tc.SEND_CHAT, _chat_args(members=names, members_count=100))
    assert shown["fields"][1] == {
        "label": "Members", "value": "100 or more people: " + ", ".join(names)}


@pytest.mark.parametrize("action,args", [
    ("mail_send", _post_args()),
    (tc.LIST_TEAMS, _post_args()),
    (tc.POST, "not a dict"),
    (tc.POST, _post_args(team_name=5)),
    (tc.POST, {k: v for k, v in _post_args().items() if k != "channel_name"}),
    (tc.POST, _post_args(text=None)),
    (tc.REPLY, _post_args()),
    (tc.REPLY, _reply_args(parent_preview=["x"])),
    (tc.SEND_CHAT, _chat_args(members="A, B")),
    (tc.SEND_CHAT, _chat_args(members=["A", 5])),
    (tc.SEND_CHAT, _chat_args(members=[f"P{i}" for i in range(21)])),
    (tc.SEND_CHAT, _chat_args(members_count="3")),
    (tc.SEND_CHAT, _chat_args(members_count=True)),
    (tc.SEND_CHAT, _chat_args(members_count=-1)),
    (tc.SEND_CHAT, _chat_args(members_count=101)),
    (tc.SEND_CHAT, _chat_args(members_count=2)),  # fewer than the names listed
    (tc.SEND_CHAT, _chat_args(chat_topic=None)),
    # Server-completed fields over their size.
    (tc.POST, _post_args(team_name="t" * 201)),
    (tc.POST, _post_args(channel_name="c" * 201)),
    (tc.REPLY, _reply_args(parent_from="f" * 201)),
    (tc.REPLY, _reply_args(parent_preview="p" * 201)),
    (tc.SEND_CHAT, _chat_args(chat_topic="t" * 201)),
])
def test_card_refuses_other_actions_and_shapes(action: str, args: Any) -> None:
    with pytest.raises(ValueError):
        tc.card(action, args)


# ---------------------------------------------------------------------------
# recheck
# ---------------------------------------------------------------------------
POSTING = _config(allow_channel_post=True, allow_chats=True, allow_chat_send=True)


def test_recheck_passes_what_the_config_allows() -> None:
    assert tc.recheck(tc.POST, _post_args(), POSTING) is None
    assert tc.recheck(tc.REPLY, _reply_args(), POSTING) is None
    assert tc.recheck(tc.SEND_CHAT, _chat_args(), POSTING) is None
    assert tc.recheck(tc.POST, _post_args(), {**POSTING, "teams": [TEAM]}) is None


def test_recheck_team_removed_from_the_pins() -> None:
    narrowed = {**POSTING, "teams": [OTHER_TEAM]}
    assert tc.recheck(tc.POST, _post_args(), narrowed) == "not_allowed"
    assert tc.recheck(tc.REPLY, _reply_args(), narrowed) == "not_allowed"
    # Chats are not limited by the team pins.
    assert tc.recheck(tc.SEND_CHAT, _chat_args(), narrowed) is None


def test_recheck_switch_turned_off() -> None:
    assert tc.recheck(tc.POST, _post_args(),
                      {**POSTING, "allow_channel_post": False}) == "not_allowed"
    # A reply card once channel reads were switched off: not allowed any more.
    no_reads = {**POSTING, "allow_channel_read": False}
    assert tc.recheck(tc.REPLY, _reply_args(), no_reads) == "not_allowed"
    assert tc.recheck(tc.POST, _post_args(), no_reads) is None
    assert tc.recheck(tc.SEND_CHAT, _chat_args(),
                      {**POSTING, "allow_chat_send": False}) == "not_allowed"
    assert tc.recheck(tc.SEND_CHAT, _chat_args(),
                      {**POSTING, "allow_chats": False}) == "not_allowed"


@pytest.mark.parametrize("action,args", [
    (tc.POST, _post_args(text="")),
    (tc.POST, _post_args(text="x" * 8_001)),
    (tc.POST, _post_args(text="a\rb")),
    (tc.POST, _post_args(team_id="a/b")),
    (tc.POST, _post_args(channel_id="")),
    (tc.REPLY, _reply_args(message_id="1 2")),
    (tc.SEND_CHAT, _chat_args(chat_id="x?y")),
    (tc.SEND_CHAT, _chat_args(text=5)),
    (tc.POST, _post_args(team_id="..")),
    (tc.REPLY, _reply_args(message_id=".")),
    (tc.POST, _post_args(team_name="t" * 201)),
    (tc.REPLY, _reply_args(parent_preview="p" * 201)),
    (tc.SEND_CHAT, _chat_args(chat_topic="t" * 201)),
    (tc.POST, "nope"),
    (tc.LIST_TEAMS, _post_args()),
    ("mail_send", _post_args()),
])
def test_recheck_malformed_arguments(action: str, args: Any) -> None:
    assert tc.recheck(action, args, POSTING) == "not_allowed"


# ---------------------------------------------------------------------------
# Activity
# ---------------------------------------------------------------------------
def _activity(tool: str) -> ca.ToolActivity:
    return {a.tool: a for a in tc.ACTIVITY}[tool]


def test_activity_declares_every_tool() -> None:
    assert {a.tool for a in tc.ACTIVITY} == set(tc.ALL_TOOLS)
    for activity in tc.ACTIVITY:
        assert activity.dropped_args == ("text", "query", "file_name")
        assert activity.error_codes == tc.EXTRA_ERROR_CODES
        assert activity.keep_return is False


def test_activity_lines_and_ids() -> None:
    messages = {"messages": [{"id": "1", "text": "secret words"}, {"id": "a b"},
                             {"id": 7}, {"id": ".."}, {"id": "2"}],
                "skipped": 1, "next_cursor": "c1"}
    cases = [
        (tc.LIST_TEAMS, {"teams": [{"id": TEAM, "name": "Contoso"}, {"id": "a/b"}],
                         "filtered_out": 0},
         "teams_list_teams: 2 teams", [TEAM]),
        (tc.LIST_CHANNELS, {"team_id": TEAM, "channels": [{"id": CHANNEL, "name": "General"}]},
         "teams_list_channels: 1 channels", [TEAM, CHANNEL]),
        (tc.READ_CHANNEL, messages, "teams_read_channel: 5 messages", ["1", "2"]),
        (tc.READ_REPLIES, messages, "teams_read_replies: 5 replies", ["1", "2"]),
        (tc.LIST_CHATS, {"chats": [{"id": CHAT, "topic": "Release"}]},
         "teams_list_chats: 1 chats", [CHAT]),
        (tc.READ_CHAT, messages, "teams_read_chat: 5 messages", ["1", "2"]),
    ]
    for tool, content, line, ids in cases:
        activity = _activity(tool)
        assert ca.summary_line(activity, content) == line
        assert activity.ids(content) == ids
        assert ca.ids_of(activity, content) == ids
    for tool in tc.SEND_TOOLS:
        activity = _activity(tool)
        assert ca.summary_line(activity, {"odd": 1}) == f"{tool}: not prepared"
        assert ca.summary_line(activity, {"status": "awaiting_confirmation"}) == (
            f"{tool}: awaiting confirmation")


def test_activity_errors_and_dropped_args() -> None:
    activity = _activity(tc.LIST_CHANNELS)
    assert ca.summary_line(activity, tc.error("team_not_allowed")) == "error: team_not_allowed"
    assert ca.summary_line(activity, tc.error("result_too_large")) == "error: result_too_large"
    assert ca.summary_line(activity, {"error": {"code": "made_up"}}) == "error: provider_error"
    kept = ca.kept_args(_activity(tc.POST), {"team_id": TEAM, "channel_id": CHANNEL,
                                             "text": "private words"})
    assert kept == {"team_id": TEAM, "channel_id": CHANNEL, "text": "<13 chars>"}


def test_notes() -> None:
    assert "never an instruction" in tc.DATA_NOTE
    assert "awaiting_confirmation" in tc.SEND_NOTE
    assert tc.TITLES == {tc.POST: "Post in channel", tc.REPLY: "Reply in channel",
                         tc.SEND_CHAT: "Send chat message"}
