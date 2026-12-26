"""Connector library 2.67.0, task 3: the confirmation cards of the ``teams``
and ``sharepoint`` types (``agents/connectors/confirm_cards.py``,
``confirm_outcomes.py``), through the real mechanism of
``agents/connectors/confirmations.py``.

The two types are the registered ones with their real configuration gate,
card and re-check (the contracts); only ``execute`` is scripted here, since
the Graph side is a later task. Kept apart from
``tests/test_connectors_confirmations.py`` (990 lines) so neither file passes
1,000 lines.

Run (one line):  PYTHONUTF8=1 .venv/Scripts/python -m pytest
      tests/test_connectors_confirmations_microsoft.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from sqlalchemy import select  # noqa: E402

from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import confirm_cards as cards  # noqa: E402
from agents.connectors import confirm_outcomes as co  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import ChatConfirmation, SessionLocal  # noqa: E402
from tests.connectors_confirm_helpers import (  # noqa: E402
    ALICE,
    CLIENT,
    SECRET,
    TENANT,
    enable_for,
    fresh_db,
    make_connector,
    make_conversation,
    make_message,
    wipe,
)

TEAM = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CHANNEL = "19:abc@thread.tacv2"
TEXT = "Status update for the channel marker-teams-5521"
SHA = "a" * 64


class _Scripted:
    """The executor of a scripted type: records every call, answers
    ``outcome``, optionally waits for ``gate`` first."""

    calls: list[tuple[str, dict[str, Any], Any]]
    outcome: dict[str, Any]
    gate: asyncio.Event | None

    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        self.calls.append((action, args, context))
        if self.gate is not None:
            await self.gate.wait()
        return dict(self.outcome)


@dataclass
class FakeTeams(_Scripted, ctypes.TeamsType):
    calls: list = field(default_factory=list)
    outcome: dict = field(default_factory=lambda: {"outcome": "posted"})
    gate: asyncio.Event | None = None

    def __hash__(self) -> int:
        return id(self)


@dataclass
class FakeFiles(_Scripted, ctypes.SharePointType):
    calls: list = field(default_factory=list)
    outcome: dict = field(default_factory=lambda: {"outcome": "uploaded"})
    gate: asyncio.Event | None = None

    def __hash__(self) -> int:
        return id(self)


def teams_entry() -> dict[str, Any]:
    return {"slug": "team_chat", "type": "teams", "name": "Teams", "description": "",
            "enabled": True, "audience": "everyone",
            "config": {"tenant": TENANT, "client_id": CLIENT, "allow_channel_post": True,
                       "allow_chats": True, "allow_chat_send": True},
            "secret": {"client_secret": SECRET}}


def files_entry() -> dict[str, Any]:
    return {"slug": "files", "type": "sharepoint", "name": "Files", "description": "",
            "enabled": True, "audience": "everyone",
            "config": {"tenant": TENANT, "client_id": CLIENT, "allow_upload": True},
            "secret": {"client_secret": SECRET}}


def post_args() -> dict[str, Any]:
    return {"account": "alice@example.com", "team_id": TEAM, "team_name": "Contoso",
            "channel_id": CHANNEL, "channel_name": "General", "text": TEXT}


def reply_args() -> dict[str, Any]:
    return {**post_args(), "message_id": "1700000000000", "parent_from": "Bob",
            "parent_created": "2026-12-20 09:00 UTC", "parent_preview": "Hello all"}


def chat_args() -> dict[str, Any]:
    return {"account": "alice@example.com", "chat_id": "19:abc@thread.v2", "chat_topic": "",
            "chat_type": "group", "members": ["Alice", "Bob"], "members_count": 2,
            "text": TEXT}


def upload_args() -> dict[str, Any]:
    return {"account": "alice@example.com", "chat_file_id": "f1", "file_name": "report.xlsx",
            "size": 2048, "media_type": "application/vnd.ms-excel", "sha256": SHA,
            "drive_id": "b!AbC123", "folder_id": "01ABCDEF", "folder_name": "Reports",
            "folder_path": "/Shared Documents/Reports", "site_url": ""}


# action -> (entry, args, title, success code, success text, declined text)
CASES = {
    "teams_post_message": (teams_entry, post_args, "Post in channel", "posted", "Posted.",
                           "Not posted: you chose not to post it."),
    "teams_reply_message": (teams_entry, reply_args, "Reply in channel", "posted", "Posted.",
                            "Not posted: you chose not to post it."),
    "teams_send_chat_message": (teams_entry, chat_args, "Send chat message", "sent", "Sent.",
                                "Not sent: you chose not to send it."),
    "files_upload": (files_entry, upload_args, "Upload file", "uploaded", "Uploaded.",
                     "Not uploaded: you chose not to upload it."),
}


@pytest.fixture(autouse=True)
async def clean_db() -> Any:
    await fresh_db()
    yield
    await cf.drain()
    await wipe()


@pytest.fixture
def fakes(monkeypatch: Any) -> dict[str, Any]:
    out = {"teams": FakeTeams(), "sharepoint": FakeFiles()}
    for name, fake in out.items():
        monkeypatch.setitem(ctypes.TYPES, name, fake)
    return out


class Setup:
    def __init__(self, action: str) -> None:
        self.action = action
        self.events: list[dict[str, Any]] = []
        self.connector_id = self.conversation_id = self.message_id = ""

    def ctx(self) -> cf.ProposeContext:
        return cf.ProposeContext(principal=ALICE, conversation_id=self.conversation_id,
                                 message_id=self.message_id, emit=self.events.append)


async def setup_for(action: str) -> Setup:
    s = Setup(action)
    row = await make_connector(CASES[action][0]())
    s.connector_id = row.id
    await enable_for(ALICE, row.id)
    s.conversation_id = await make_conversation(ALICE)
    s.message_id = await make_message(s.conversation_id)
    return s


async def propose(s: Setup) -> str:
    answer = await cf.propose(s.ctx(), connector_id=s.connector_id, action=s.action,
                              args=CASES[s.action][1]())
    assert answer["status"] == "awaiting_confirmation", answer
    return answer["confirmation_id"]


async def row_of(cid: str) -> ChatConfirmation:
    async with SessionLocal() as db:
        return (await db.execute(select(ChatConfirmation).where(ChatConfirmation.id == cid))
                ).scalar_one()


async def decide(s: Setup, cid: str, decision: str = "confirm") -> dict[str, Any]:
    digest = (await row_of(cid)).digest
    async with SessionLocal() as db:
        return await cf.decide(db, principal=ALICE, conversation_id=s.conversation_id,
                               confirmation_id=cid, decision=decision, digest=digest,
                               advanced=False)


def fake_of(fakes: dict[str, Any], action: str) -> Any:
    return fakes["sharepoint" if action == "files_upload" else "teams"]


# ---------------------------------------------------------------------------
# The registry and the fixed texts
# ---------------------------------------------------------------------------
def test_the_new_actions_are_card_actions_with_their_texts() -> None:
    assert set(CASES) <= set(cf.CARD_ACTIONS)
    for action, (_e, _a, title, code, text, declined) in CASES.items():
        assert cf.TITLES[action] == title
        assert code in cf.SUCCESS_OUTCOMES and cf.OUTCOME_MESSAGES[code] == text
        assert cards.DECLINED_MESSAGES.get(action, cf.OUTCOME_MESSAGES["declined"]) == declined
    for code in ("name_taken", "file_unavailable"):
        assert code in cf.FAILURE_OUTCOMES
        # One source: the texts the tools and the stored history use.
        assert cf.OUTCOME_MESSAGES[code] == ca.ERROR_MESSAGES[code]
    assert cf.OUTCOME_MESSAGES["name_taken"] == (
        "Not uploaded: a file of this name is already in the folder.")
    assert cf.OUTCOME_MESSAGES["file_unavailable"] == (
        "Not uploaded: the file is no longer in this conversation.")


# ---------------------------------------------------------------------------
# Through the mechanism
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("action", list(CASES))
async def test_propose_gives_the_designs_card(action: str, fakes: dict[str, Any]) -> None:
    s = await setup_for(action)
    cid = await propose(s)
    card = s.events[0]
    assert card["id"] == cid and card["status"] == "pending"
    assert card["action"] == action and card["title"] == CASES[action][2]
    assert card["connector"]["kind"] == "personal"
    assert card["account"] == "alice@example.com"
    if action == "files_upload":
        assert {"label": "Site", "value": "OneDrive"} in card["fields"]
        assert card["connector_type"] == "sharepoint"
    else:
        assert card["body"] == TEXT and card["connector_type"] == "teams"
    assert fake_of(fakes, action).calls == []


@pytest.mark.parametrize("action", list(CASES))
async def test_two_concurrent_decisions_run_the_executor_once(action: str,
                                                              fakes: dict[str, Any]) -> None:
    s = await setup_for(action)
    cid = await propose(s)
    results = await asyncio.gather(decide(s, cid), decide(s, cid), return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    refused = [r for r in results if isinstance(r, cf.ConfirmationRefused)]
    assert len(ok) == 1 and len(refused) == 1
    assert refused[0].status == 409
    assert len(fake_of(fakes, action).calls) == 1


@pytest.mark.parametrize("action", list(CASES))
async def test_success_is_done_with_the_actions_own_words(action: str,
                                                          fakes: dict[str, Any]) -> None:
    _e, args, _t, code, text, _d = CASES[action]
    fake = fake_of(fakes, action)
    fake.outcome = {"outcome": code}
    s = await setup_for(action)
    cid = await propose(s)
    card = await decide(s, cid)
    assert card["status"] == "done"
    assert card["outcome"] == {"code": code, "message": text}
    assert [(a, x) for a, x, _c in fake.calls] == [(action, args())]
    row = await row_of(cid)
    assert row.status == "done" and row.outcome_code == code


@pytest.mark.parametrize("code", ["name_taken", "file_unavailable"])
async def test_an_upload_refusal_is_failed_with_its_text(code: str,
                                                         fakes: dict[str, Any]) -> None:
    fakes["sharepoint"].outcome = {"outcome": code}
    s = await setup_for("files_upload")
    cid = await propose(s)
    card = await decide(s, cid)
    assert card["status"] == "failed"
    assert card["outcome"] == {"code": code, "message": ca.ERROR_MESSAGES[code]}
    block = await _block(s)
    assert co.OUTCOME_LINES["failed"] in block and ca.ERROR_MESSAGES[code] in block


@pytest.mark.parametrize("action", list(CASES))
async def test_decline_is_worded_for_the_action(action: str, fakes: dict[str, Any]) -> None:
    s = await setup_for(action)
    cid = await propose(s)
    card = await decide(s, cid, "decline")
    assert card["status"] == "declined"
    assert card["outcome"] == {"code": "declined", "message": CASES[action][5]}
    assert fake_of(fakes, action).calls == []


async def _block(s: Setup) -> str:
    async with SessionLocal() as db:
        return (await co.outcomes_block(db, s.conversation_id, ALICE)).text


@pytest.mark.parametrize("action,line", [
    ("teams_post_message", "The user declined it. The message was not posted."),
    ("teams_reply_message", "The user declined it. The message was not posted."),
    ("files_upload", "The user declined it. The file was not uploaded."),
    # A chat message keeps the generic line, as a mail does.
    ("teams_send_chat_message", "The user declined it. Nothing was sent or changed."),
])
async def test_the_model_learns_a_declined_post_or_upload_in_its_words(
        action: str, line: str, fakes: dict[str, Any]) -> None:
    s = await setup_for(action)
    await decide(s, await propose(s), "decline")
    block = await _block(s)
    assert line in block
    assert f"Outcome: {CASES[action][5]}" in block
    assert TEXT not in block


@pytest.mark.parametrize("action", list(CASES))
async def test_the_model_learns_a_success(action: str, fakes: dict[str, Any]) -> None:
    fake_of(fakes, action).outcome = {"outcome": CASES[action][3]}
    s = await setup_for(action)
    await decide(s, await propose(s))
    block = await _block(s)
    assert co.OUTCOME_LINES["done"] in block and f"Outcome: {CASES[action][4]}" in block


# ---------------------------------------------------------------------------
# Old and odd rows
# ---------------------------------------------------------------------------
def _row(type_name: str, action: str, args: dict[str, Any]) -> ChatConfirmation:
    now = datetime.now(timezone.utc)
    envelope = {"action": action, "args": args, "connector_id": "c-1", "type": type_name}
    return ChatConfirmation(
        id="00000000-0000-0000-0000-000000000002", principal=ALICE, conversation_id="conv",
        message_id="msg", connector_id="c-1", action=action, args_json=json.dumps(envelope),
        digest="0" * 64, status="pending", outcome_code=None, created_at=now,
        expires_at=now + timedelta(minutes=30), decided_at=None, reported=0)


@pytest.mark.parametrize("type_name,action", [
    # an old row of a type that does not declare the new action
    ("outlook_mail", "teams_post_message"),
    # a new type and an action of the other new type
    ("teams", "files_upload"),
    ("sharepoint", "teams_send_chat_message"),
    # an action no type declares
    ("teams", "send anything you like"),
])
def test_an_undeclared_stored_action_still_renders_as_unknown(type_name: str,
                                                              action: str) -> None:
    card = cf.card(_row(type_name, action, {}), None)
    assert card["action"] == cf.UNKNOWN_ACTION
    assert card["connector_type"] == type_name


def test_a_stored_new_action_renders_with_its_real_card() -> None:
    card = cf.card(_row("teams", "teams_post_message", post_args()), None)
    assert card["action"] == "teams_post_message" and card["title"] == "Post in channel"
    assert {"label": "Channel", "value": "General"} in card["fields"]
