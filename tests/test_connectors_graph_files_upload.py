"""The SharePoint upload of the connector type ``sharepoint``
(``agents/connectors/graph_files_upload.py``): the proposal ``files_upload``
(a file an agent made in THIS conversation, a folder read from Graph, a
card) and the executor (the chat file and the folder read again, then ONE
``PUT`` that never overwrites), on an ``httpx.MockTransport`` standing in for
Microsoft Graph and the real confirmation mechanism on the SQLite test
database.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_graph_files_upload.py -q
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from sqlalchemy import delete, select, update  # noqa: E402

from agents.auth import current_principal  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import files_contract as fc  # noqa: E402
from agents.connectors import graph_files as gf  # noqa: E402
from agents.connectors import graph_files_upload as gfu  # noqa: E402
from agents.connectors import graph_http as gh  # noqa: E402
from agents.connectors import turn as ct  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import (  # noqa: E402
    ChatConfirmation,
    ChatFile,
    McpOAuthToken,
    SessionLocal,
    upsert_user_token,
)
from tests import connectors_confirm_helpers as h  # noqa: E402

ALICE, BOB = h.ALICE, h.BOB
KIND = ctypes.TYPES["sharepoint"]
HOST = "contoso.sharepoint.com"
SITE = f"https://{HOST}/sites/finance"
OTHER_SITE = f"https://{HOST}/sites/hr"
DRIVE = "b!drive-AbC_1"
FOLDER_ITEM = "01FOLDERXYZ"
FOLDER_ID = f"{DRIVE}:{FOLDER_ITEM}"
# What a file, a folder or a site holds: never in a log line or an error.
FILE_NAME = "Plan marker-name-4411.xlsx"
FOLDER_NAME = "Reports marker-folder-7302"
DATA = b"PK\x03\x04 the workbook bytes marker-bytes-5150" * 40
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
QUERY = b"@microsoft.graph.conflictBehavior=fail"


def folder(**extra: Any) -> dict[str, Any]:
    node = {"id": FOLDER_ITEM, "name": FOLDER_NAME, "folder": {"childCount": 2},
            "webUrl": f"{SITE}/Shared%20Documents/Archive/{FOLDER_NAME.replace(' ', '%20')}",
            "parentReference": {"driveId": DRIVE,
                                "path": f"/drives/{DRIVE}/root:/Archive"}}
    node.update(extra)
    return node


FOLDER_PATH = f"/drives/{DRIVE}/items/{FOLDER_ITEM}"
PUT_PATH = f"{FOLDER_PATH}:/Plan%20marker-name-4411.xlsx:/content"


# ---------------------------------------------------------------------------
# The fake Graph
# ---------------------------------------------------------------------------
class _Raising(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise AssertionError("the body of an error status was read")
        yield b""  # pragma: no cover


class FakeGraph:
    """Routes by method and the raw path below /v1.0 (query left out);
    answers are taken in order, the last one repeats; records every
    request with its body."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Any]] = {}
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []

    def on(self, method: str, path: str, *answers: Any) -> None:
        self.routes[(method, path)] = list(answers)

    def puts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "PUT"]

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        self.requests.append(request)
        self.bodies.append(body)
        assert request.headers.get("authorization") == "Bearer token-alice"
        path = request.url.raw_path.decode().split("?")[0].removeprefix("/v1.0")
        answers = self.routes.get((request.method, path))
        if not answers:
            return httpx.Response(404, stream=_Raising())
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, int):
            return httpx.Response(answer, stream=_Raising())
        status, payload = answer
        return httpx.Response(status, json=payload)


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(gh, "HTTP_TRANSPORT", httpx.MockTransport(fake.handler))

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(gh, "sleep", no_sleep)
    return fake


@pytest.fixture(autouse=True)
async def _clean():
    await h.fresh_db()
    async with SessionLocal() as s:
        await s.execute(delete(McpOAuthToken))
        await s.execute(delete(ChatFile))
        await s.commit()
    token = current_principal.set(ALICE)
    yield
    current_principal.reset(token)
    await cf.drain(5)
    async with SessionLocal() as s:
        await s.execute(delete(ChatFile))
        await s.commit()
    await h.wipe()


# ---------------------------------------------------------------------------
# Set-up
# ---------------------------------------------------------------------------
def files_entry(**config: Any) -> dict[str, Any]:
    return {"slug": "files", "type": "sharepoint", "name": "Files", "description": "",
            "enabled": True, "audience": "everyone",
            "config": {"tenant": h.TENANT, "client_id": h.CLIENT, "allow_upload": True,
                       **config},
            "secret": {"client_secret": h.SECRET}}


async def add_file(conversation_id: str, *, principal: str = ALICE, kind: str = "generated",
                   name: str = FILE_NAME, data: bytes = DATA,
                   media_type: str = XLSX) -> str:
    async with SessionLocal() as s:
        row = ChatFile(conversation_id=conversation_id, message_id=None, principal=principal,
                       kind=kind, name=name, media_type=media_type, size=len(data), data=data)
        s.add(row)
        await s.commit()
        return row.id


async def setup(*, scope: str | None = None, **config: Any) -> dict[str, Any]:
    """A sharepoint entry with uploads, enabled and signed in by Alice, a
    conversation, a turn's message and a generated file of that turn."""
    row = await h.make_connector(files_entry(**config))
    await h.enable_for(ALICE, row.id)
    key = KIND.sign_in_key(json.loads(row.config_json))
    async with SessionLocal() as s:
        await upsert_user_token(
            s, user_id=ALICE, server_key=key, access_token="token-alice",
            refresh_token=None, token_type="Bearer", scope=scope,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        await s.execute(update(McpOAuthToken).where(McpOAuthToken.server_key == key)
                        .values(account_label="alice@example.com"))
        await s.commit()
    cid = await h.make_conversation(ALICE)
    mid = await h.make_message(cid)
    fid = await add_file(cid)
    return {"row": row, "key": key, "cid": cid, "mid": mid, "fid": fid, "cards": [],
            "config": KIND.check_config(json.loads(row.config_json))}


def turn_context(env: dict[str, Any]) -> ct.TurnContext:
    row = env["row"]
    return ct.TurnContext(
        connector_id=row.id, slug=row.slug, name=row.name, type=row.type, kind="personal",
        status="connected", config=env["config"], principal=ALICE, owner=ALICE,
        sign_in_key=env["key"], conversation_id=env["cid"], access="basic",
        propose=cf.ProposeContext(principal=ALICE, conversation_id=env["cid"],
                                  message_id=env["mid"], emit=env["cards"].append))


async def propose(env: dict[str, Any], chat_file_id: Any = None, folder_id: Any = FOLDER_ID,
                  file_name: Any = None) -> dict[str, Any]:
    ctx = turn_context(env)
    client = gh.GraphClient.for_user(ctx.sign_in_key, ctx.owner)
    try:
        files = gf.FilesTools(client, ctx)
        return await gfu.propose_upload(files, env["fid"] if chat_file_id is None
                                        else chat_file_id, folder_id, file_name)
    finally:
        await client.aclose()


async def stored(cid: str) -> ChatConfirmation:
    async with SessionLocal() as s:
        return (await s.execute(select(ChatConfirmation).where(ChatConfirmation.id == cid))
                ).scalar_one()


async def proposed(env: dict[str, Any], graph: FakeGraph, **kw: Any) -> str:
    graph.on("GET", FOLDER_PATH, (200, folder()))
    answer = await propose(env, **kw)
    assert answer["status"] == "awaiting_confirmation", answer
    return answer["confirmation_id"]


async def args_of(cid: str) -> dict[str, Any]:
    return json.loads((await stored(cid)).args_json)["args"]


def execute_context(env: dict[str, Any]) -> cf.ExecuteContext:
    row = env["row"]
    return cf.ExecuteContext(principal=ALICE, conversation_id=env["cid"],
                             confirmation_id="c-1", connector_id=row.id, slug=row.slug,
                             type=row.type, config=env["config"], owner=ALICE,
                             sign_in_key=env["key"])


async def decide(env: dict[str, Any], cid: str) -> dict[str, Any]:
    digest = (await stored(cid)).digest
    async with SessionLocal() as db:
        return await cf.decide(db, principal=ALICE, conversation_id=env["cid"],
                               confirmation_id=cid, decision="confirm", digest=digest,
                               advanced=False)


def code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


# ---------------------------------------------------------------------------
# The proposal
# ---------------------------------------------------------------------------
async def test_a_proposal_stores_the_card_and_sends_nothing(graph) -> None:
    env = await setup(sites=[SITE])
    cid = await proposed(env, graph)
    card = env["cards"][0]
    assert card["id"] == cid and card["title"] == "Upload file"
    assert card["action"] == "files_upload" and card["account"] == "alice@example.com"
    assert card["fields"] == [
        {"label": "Site", "value": SITE},
        {"label": "Folder", "value": f"/Archive/{FOLDER_NAME}"},
        {"label": "File name", "value": FILE_NAME},
        {"label": "Size", "value": fc.human_size(len(DATA))},
        {"label": "Type", "value": XLSX},
    ]
    assert graph.puts() == []
    assert [r.method for r in graph.requests] == ["GET"]
    args = await args_of(cid)
    assert args == {"account": "alice@example.com", "chat_file_id": env["fid"],
                    "file_name": FILE_NAME, "size": len(DATA), "media_type": XLSX,
                    "sha256": hashlib.sha256(DATA).hexdigest(), "drive_id": DRIVE,
                    "folder_id": FOLDER_ITEM, "folder_name": FOLDER_NAME,
                    "folder_path": f"/Archive/{FOLDER_NAME}", "site_url": SITE}
    # The bytes are never stored with the request.
    assert "marker-bytes" not in (await stored(cid)).args_json


async def test_a_onedrive_folder_shows_onedrive_without_a_site_list(graph) -> None:
    env = await setup()
    graph.on("GET", FOLDER_PATH, (200, folder(
        webUrl="https://contoso-my.sharepoint.com/personal/alice_example_com/Documents/R",
        parentReference={"driveId": DRIVE, "path": f"/drives/{DRIVE}/root:"})))
    answer = await propose(env)
    assert answer["status"] == "awaiting_confirmation"
    assert env["cards"][0]["fields"][0] == {"label": "Site", "value": "OneDrive"}
    assert env["cards"][0]["fields"][1] == {"label": "Folder", "value": f"/{FOLDER_NAME}"}
    assert (await args_of(answer["confirmation_id"]))["site_url"] == ""


async def test_the_library_root_is_the_folder_slash(graph) -> None:
    env = await setup()
    graph.on("GET", FOLDER_PATH, (200, folder(name="root", root={},
                                              parentReference={"driveId": DRIVE})))
    answer = await propose(env)
    assert answer["status"] == "awaiting_confirmation"
    assert env["cards"][0]["fields"][1] == {"label": "Folder", "value": "/"}


async def test_a_given_name_must_keep_the_extension(graph) -> None:
    env = await setup()
    graph.on("GET", FOLDER_PATH, (200, folder()))
    answer = await propose(env, file_name="Budget 2027.XLSX")
    assert answer["status"] == "awaiting_confirmation"
    assert (await args_of(answer["confirmation_id"]))["file_name"] == "Budget 2027.XLSX"
    for bad in ("Budget.docx", "Budget", "../evil.xlsx", "x.xlsx.", 5, "a/b.xlsx"):
        refused = await propose(env, file_name=bad)
        assert code(refused) == "invalid_argument"
        assert refused["error"]["argument"] == "file_name"
    assert len(env["cards"]) == 1


async def test_a_stored_name_that_breaks_the_rule_needs_a_name(graph) -> None:
    env = await setup()
    env["fid"] = await add_file(env["cid"], name="Résumé, final.xlsx")
    graph.on("GET", FOLDER_PATH, (200, folder()))
    refused = await propose(env)
    assert code(refused) == "invalid_argument" and refused["error"]["argument"] == "file_name"
    assert (await propose(env, file_name="Resume final.xlsx"))["status"] == (
        "awaiting_confirmation")


@pytest.mark.parametrize("which", ["upload", "other_conversation", "other_principal",
                                   "unknown", "bad_form"])
async def test_only_a_file_an_agent_made_in_this_conversation(which: str, graph) -> None:
    env = await setup()
    graph.on("GET", FOLDER_PATH, (200, folder()))
    if which == "upload":
        fid = await add_file(env["cid"], kind="upload")
    elif which == "other_conversation":
        fid = await add_file(await h.make_conversation(ALICE))
    elif which == "other_principal":
        fid = await add_file(env["cid"], principal=BOB)
    elif which == "unknown":
        fid = "00000000-0000-0000-0000-00000000dead"
    else:
        fid = "../" + env["fid"]
    refused = await propose(env, chat_file_id=fid)
    assert refused == {"error": {"code": "invalid_argument",
                                 "message": fc.ERROR_MESSAGES["invalid_argument"],
                                 "argument": "chat_file_id", "rule": fc.CHAT_FILE_RULE}}
    assert graph.requests == [] and env["cards"] == []


async def test_a_file_over_the_cap_is_too_large(graph, monkeypatch) -> None:
    env = await setup()
    monkeypatch.setattr(fc, "UPLOAD_MAX_BYTES", len(DATA) - 1)
    refused = await propose(env)
    assert code(refused) == "file_too_large" and graph.requests == []


async def test_the_stored_size_is_judged_before_the_bytes_are_copied(graph,
                                                                    monkeypatch) -> None:
    env = await setup()

    class _Row:
        name, media_type, size = "big.xlsx", "application/octet-stream", 50 * 1024 * 1024

        @property
        def data(self) -> bytes:
            raise AssertionError("the bytes of a file over the cap were read")

    async def big_row(*_args: Any) -> Any:
        return _Row()

    monkeypatch.setattr(gfu, "_chat_file", big_row)
    refused = await propose(env)
    assert code(refused) == "file_too_large" and graph.requests == []


async def test_the_folder_must_be_a_folder_within_the_sites(graph) -> None:
    env = await setup(sites=[SITE])
    graph.on("GET", FOLDER_PATH, (200, folder(folder=None, file={"mimeType": "x"})))
    assert code(await propose(env)) == "not_a_folder"
    graph.on("GET", FOLDER_PATH, (200, folder(webUrl=f"{OTHER_SITE}/Shared%20Documents/R")))
    assert code(await propose(env)) == "site_not_allowed"
    graph.on("GET", FOLDER_PATH, 404)
    assert code(await propose(env)) == "not_found"
    graph.on("GET", FOLDER_PATH, (200, folder(webUrl="https://example.com/R")))
    assert code(await propose(env)) == "provider_error"
    refused = await propose(env, folder_id="not a folder id")
    assert code(refused) == "invalid_argument" and refused["error"]["argument"] == "folder_id"
    assert env["cards"] == [] and graph.puts() == []


async def test_the_tool_exists_only_with_allow_upload(graph) -> None:
    env = await setup()
    ctx = turn_context(env)
    client = gh.GraphClient(httpx.Auth())
    try:
        names = list(gf.toolset_for(client, ctx).tools)
        assert fc.UPLOAD in names
        ctx.config = {**ctx.config, "allow_upload": False}
        assert fc.UPLOAD not in gf.toolset_for(client, ctx).tools
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# The executor, through the real mechanism
# ---------------------------------------------------------------------------
async def test_a_click_uploads_once_and_never_overwrites(graph) -> None:
    env = await setup(sites=[SITE])
    cid = await proposed(env, graph)
    graph.on("PUT", PUT_PATH, (201, {"id": "01NEW", "name": FILE_NAME}))
    card = await decide(env, cid)
    assert card["status"] == "done"
    assert card["outcome"] == {"code": "uploaded", "message": "Uploaded."}
    [put] = graph.puts()
    assert put.url.raw_path.split(b"?", 1)[1] == QUERY
    assert put.headers["content-type"] == XLSX
    assert graph.bodies[graph.requests.index(put)] == DATA
    # The folder was read again right before the PUT.
    assert [r.method for r in graph.requests] == ["GET", "GET", "PUT"]


async def test_a_put_refused_401_is_resent_once_by_the_real_auth(graph, monkeypatch) -> None:
    # Graph refused the token: the user's auth (PerUserOAuth2Auth, through
    # GraphClient.for_user) refreshes once and re-sends the refused PUT (not
    # processed: no second file). A second 401 is sign_in_required.
    from agents.oauth2 import PerUserOAuth2Auth

    refreshed: list[str] = []

    async def force_refresh(self, user_id, config):
        refreshed.append(user_id)
        return "token-alice", "Bearer"

    monkeypatch.setattr(PerUserOAuth2Auth, "_force_refresh", force_refresh)
    env = await setup()
    cid = await proposed(env, graph)
    # httpx drains a 401's body inside its auth loop: a plain 401 here.
    graph.on("PUT", PUT_PATH, httpx.Response(401), (201, {"id": "01NEW"}))
    card = await decide(env, cid)
    assert card["outcome"]["code"] == "uploaded" and refreshed == [ALICE]
    puts = graph.puts()
    assert len(puts) == 2
    assert [graph.bodies[graph.requests.index(p)] for p in puts] == [DATA, DATA]
    assert all(p.url.raw_path.split(b"?", 1)[1] == QUERY for p in puts)
    again = await proposed(env, graph)
    graph.on("PUT", PUT_PATH, httpx.Response(401))
    assert (await decide(env, again))["outcome"]["code"] == "sign_in_required"
    assert len(graph.puts()) == 4


async def test_two_concurrent_decisions_upload_once(graph) -> None:
    env = await setup()
    cid = await proposed(env, graph)
    graph.on("PUT", PUT_PATH, (201, {"id": "01NEW"}))
    results = await asyncio.gather(decide(env, cid), decide(env, cid),
                                   return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert [r.status for r in results if isinstance(r, cf.ConfirmationRefused)] == [409]
    assert len(graph.puts()) == 1


@pytest.mark.parametrize("answer,outcome", [
    (409, "name_taken"),
    (423, "provider_error"),
    (403, "forbidden"),
    (500, "outcome_unknown"),
    (503, "outcome_unknown"),
    ((200, {"id": "01OLD"}), "outcome_unknown"),
    (httpx.ReadTimeout("slow"), "outcome_unknown"),
    (httpx.RemoteProtocolError("gone"), "outcome_unknown"),
    (httpx.ConnectError("never connected"), "provider_error"),
])
async def test_the_one_put_maps_to_an_outcome(answer: Any, outcome: str, graph,
                                              caplog) -> None:
    env = await setup()
    cid = await proposed(env, graph)
    graph.on("PUT", PUT_PATH, answer)
    with caplog.at_level(logging.INFO):
        result = await gfu.execute(fc.UPLOAD, await args_of(cid), execute_context(env))
    assert result == {"outcome": outcome}
    assert len(graph.puts()) == 1
    if answer == (200, {"id": "01OLD"}):
        assert any(r.levelno == logging.WARNING and "200" in r.getMessage()
                   for r in caplog.records)
    for marker in ("marker-name", "marker-folder", "finance", "marker-bytes", "token-alice"):
        assert marker not in caplog.text


@pytest.mark.parametrize("change", ["deleted", "changed", "moved"])
async def test_a_chat_file_gone_or_changed_at_the_click_is_not_uploaded(change: str,
                                                                        graph) -> None:
    env = await setup()
    cid = await proposed(env, graph)
    graph.on("PUT", PUT_PATH, (201, {"id": "01NEW"}))
    async with SessionLocal() as s:
        query = select(ChatFile).where(ChatFile.id == env["fid"])
        row = (await s.execute(query)).scalar_one()
        if change == "deleted":
            await s.delete(row)
        elif change == "changed":
            row.data = DATA[:-1] + b"!"  # same size, other bytes
        else:
            row.conversation_id = await h.make_conversation(ALICE)
        await s.commit()
    card = await decide(env, cid)
    assert card["status"] == "failed"
    assert card["outcome"] == {"code": "file_unavailable",
                               "message": cf.OUTCOME_MESSAGES["file_unavailable"]}
    assert graph.puts() == []


async def test_a_sign_in_without_write_consent_sends_nothing(graph) -> None:
    env = await setup(scope="openid Sites.Read.All Files.Read.All")
    graph.on("GET", FOLDER_PATH, (200, folder()))
    cid = (await propose(env))["confirmation_id"]
    graph.requests.clear()
    result = await gfu.execute(fc.UPLOAD, await args_of(cid), execute_context(env))
    assert result == {"outcome": "sign_in_required"} and graph.requests == []


async def test_the_folder_is_read_again_before_the_put(graph) -> None:
    env = await setup()
    cid = await proposed(env, graph)
    args = await args_of(cid)
    graph.on("PUT", PUT_PATH, (201, {"id": "01NEW"}))
    graph.on("GET", FOLDER_PATH, 404)
    assert await gfu.execute(fc.UPLOAD, args, execute_context(env)) == {"outcome": "not_found"}
    graph.on("GET", FOLDER_PATH, (200, folder(folder=None, file={})))
    assert await gfu.execute(fc.UPLOAD, args, execute_context(env)) == {"outcome": "not_found"}
    graph.on("GET", FOLDER_PATH, (200, folder(webUrl=f"{OTHER_SITE}/Shared%20Documents/R")))
    assert await gfu.execute(fc.UPLOAD, args, execute_context(env)) == {
        "outcome": "not_allowed"}
    assert graph.puts() == []


async def test_the_executor_rechecks_the_entry(graph) -> None:
    env = await setup()
    cid = await proposed(env, graph)
    args = await args_of(cid)
    ctx = execute_context(env)
    no_upload = cf.ExecuteContext(**{**ctx.__dict__,
                                     "config": {**ctx.config, "allow_upload": False}})
    pinned = cf.ExecuteContext(**{**ctx.__dict__, "config": {**ctx.config,
                                                            "sites": [OTHER_SITE]}})
    for context in (no_upload, pinned):
        assert await gfu.execute(fc.UPLOAD, args, context) == {"outcome": "not_allowed"}
    assert await gfu.execute("teams_post_message", args, ctx) == {"outcome": "not_allowed"}
    assert graph.requests[1:] == []


async def test_nothing_of_the_file_reaches_the_log(graph, caplog) -> None:
    env = await setup(sites=[SITE])
    with caplog.at_level(logging.INFO):
        cid = await proposed(env, graph)
        graph.on("PUT", PUT_PATH, 409)
        card = await decide(env, cid)
    assert card["outcome"]["code"] == "name_taken"
    for marker in ("marker-name", "marker-folder", "Archive", "finance", "marker-bytes",
                   "token-alice", "Shared"):
        assert marker not in caplog.text
