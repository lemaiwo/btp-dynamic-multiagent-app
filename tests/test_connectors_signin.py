"""Connector library, task 3: the sign-in of a connector and its status
(``agents/connectors/signin.py``, the ``connector:`` hook of
``agents/oauth2.find_oauth_spec`` and the account label of ``/oauth/callback``).

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_signin.py -q
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from agents import oauth2, oauth_routes  # noqa: E402
from agents.auth import current_principal  # noqa: E402
from agents.connectors import signin  # noqa: E402
from agents.connectors import store as cs  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConfirmation,
    ChatUserConnector,
    Connector,
    McpOAuthState,
    McpOAuthToken,
    SessionLocal,
    get_user_token,
    init_db,
    upsert_agent,
    upsert_user_token,
)

TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "11111111-2222-3333-4444-555555555555"
GOOGLE_CLIENT = "123-abc.apps.googleusercontent.com"
SECRET = "S3cr3t~value.xyz"
ALICE = "alice@example.com"
BOB = "bob@example.com"
ADMIN = "admin@example.com"
TOKEN = "access-token-value-zzz"
MCP_URL = "https://mcp.example.com/mcp"


def entry(slug: str, type_: str, config: dict[str, Any], **extra: Any) -> dict[str, Any]:
    data = {"slug": slug, "type": type_, "name": slug.replace("_", " ").title(),
            "description": "", "enabled": True, "audience": "everyone", "config": config}
    if type_ in ("outlook_mail", "outlook_calendar", "gmail", "teams", "sharepoint"):
        data["secret"] = {"client_secret": SECRET}
    data.update(extra)
    return data


_ENTRY_KEYS = ("enabled", "audience", "description", "name")


def _split(kw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    return ({k: v for k, v in kw.items() if k not in _ENTRY_KEYS},
            {k: v for k, v in kw.items() if k in _ENTRY_KEYS})


def mail(slug: str = "work_mail", **kw: Any) -> dict[str, Any]:
    cfg, extra = _split(kw)
    return entry(slug, "outlook_mail", {"tenant": TENANT, "client_id": CLIENT, **cfg}, **extra)


def calendar(slug: str = "calendar", **kw: Any) -> dict[str, Any]:
    cfg, extra = _split(kw)
    return entry(slug, "outlook_calendar", {"tenant": TENANT, "client_id": CLIENT, **cfg},
                 **extra)


def teams(slug: str = "teams", **kw: Any) -> dict[str, Any]:
    cfg, extra = _split(kw)
    return entry(slug, "teams", {"tenant": TENANT, "client_id": CLIENT, **cfg}, **extra)


def files(slug: str = "files", **kw: Any) -> dict[str, Any]:
    cfg, extra = _split(kw)
    return entry(slug, "sharepoint", {"tenant": TENANT, "client_id": CLIENT, **cfg}, **extra)


def gmail(slug: str = "old_mail") -> dict[str, Any]:
    return entry(slug, "gmail", {"client_id": GOOGLE_CLIENT})


@pytest.fixture(autouse=True)
async def clean_db(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("MCP_URL_ALLOWLIST", ".example.com")
    await init_db()

    async def wipe() -> None:
        async with SessionLocal() as s:
            for model in (ChatConfirmation, ChatUserConnector, Connector, McpOAuthToken,
                          McpOAuthState, AgentConfig):
                await s.execute(delete(model))
            await s.commit()

    await wipe()
    yield
    await wipe()
    monkeypatch.setattr(signin, "HTTP_TRANSPORT", None)


async def create(data: dict[str, Any]) -> Connector:
    async with SessionLocal() as s:
        return await cs.create_connector(s, data, principal=ADMIN)


async def token(user: str, key: str, *, scope: str | None = None, expired: bool = False,
                refresh: str | None = "refresh-value") -> None:
    expires = datetime.now(timezone.utc) + timedelta(hours=-1 if expired else 1)
    async with SessionLocal() as s:
        await upsert_user_token(s, user_id=user, server_key=key, access_token=TOKEN,
                                refresh_token=refresh, scope=scope, expires_at=expires)


async def token_row(user: str, key: str) -> McpOAuthToken | None:
    async with SessionLocal() as s:
        return await get_user_token(s, user, key)


# ---------------------------------------------------------------------------
# The spec of a sign-in key
# ---------------------------------------------------------------------------
async def test_mail_and_calendar_share_one_key_with_the_union_of_scopes() -> None:
    m = await create(mail(allow_send=True))
    c = await create(calendar())
    key = cs.sign_in_key_of(m)
    assert key == cs.sign_in_key_of(c) and key.startswith("connector:microsoft:")
    spec = await signin.spec_for_key(key)
    assert spec["authorize_url"] == (
        f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize")
    assert spec["token_url"] == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    assert spec["client_id"] == CLIENT and spec["client_secret"] == SECRET
    # In the entries' slug order, each scope once.
    assert spec["scope"].split() == [
        "offline_access", "openid", "profile", "User.Read", "Calendars.Read",
        "Calendars.Read.Shared", "Mail.ReadWrite", "Mail.Send"]
    # The hook of agents/oauth2: a connector key asks the connector module.
    assert await oauth2.find_oauth_spec(key) == spec
    config = await oauth2.find_oauth_config(key)
    assert config.client_id == CLIENT and config.client_secret == SECRET


async def test_teams_and_sharepoint_share_the_mail_sign_in_with_the_union_of_scopes() -> None:
    m = await create(mail())
    t = await create(teams(allow_channel_post=True))
    f = await create(files(allow_upload=True))
    key = cs.sign_in_key_of(m)
    assert cs.sign_in_key_of(t) == key == cs.sign_in_key_of(f)
    spec = await signin.spec_for_key(key)
    assert spec["client_id"] == CLIENT and spec["client_secret"] == SECRET
    # In the entries' slug order (files, teams, work_mail), each scope once.
    assert spec["scope"].split() == [
        "offline_access", "openid", "profile", "User.Read", "Sites.Read.All",
        "Files.ReadWrite.All", "Team.ReadBasic.All", "Channel.ReadBasic.All",
        "ChannelMessage.Read.All", "ChannelMessage.Send", "Mail.ReadWrite"]


async def test_a_disabled_entry_adds_no_scope_and_no_enabled_entry_is_no_spec() -> None:
    m = await create(mail())
    await create(calendar(enabled=False))
    key = cs.sign_in_key_of(m)
    spec = await signin.spec_for_key(key)
    assert "Calendars.Read" not in spec["scope"].split()
    assert "Calendars.ReadWrite" not in spec["scope"].split()
    assert "Mail.Send" not in spec["scope"].split()
    async with SessionLocal() as s:
        row = await cs.get_connector(s, m.id)
        await cs.update_connector(s, m.id, {
            "name": row.name, "description": "", "enabled": False, "audience": "everyone",
            "config": cs.config_of(row)}, principal=ADMIN)
    assert await signin.spec_for_key(key) is None
    assert await signin.spec_for_key("connector:microsoft:0000000000000000") is None
    assert await oauth2.find_oauth_spec("connector:unknown:x") is None


async def test_google_spec_asks_for_offline_access() -> None:
    g = await create(gmail())
    key = cs.sign_in_key_of(g)
    assert key.startswith("connector:google:")
    spec = await signin.spec_for_key(key)
    url = urlparse(spec["authorize_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        "https://accounts.google.com/o/oauth2/v2/auth")
    assert parse_qs(url.query) == {"access_type": ["offline"], "prompt": ["consent"]}
    assert spec["token_url"] == "https://oauth2.googleapis.com/token"
    assert spec["scope"].split() == [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose"]
    # begin_authorization keeps the two parameters and adds its own.
    config = oauth2.Oauth2Config.from_spec(spec)
    link = await oauth2.begin_authorization(key, config, user_id=ALICE,
                                            base_url="https://app.example.com")
    query = parse_qs(urlparse(link).query)
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert query["client_id"] == [GOOGLE_CLIENT]
    assert query["redirect_uri"] == ["https://app.example.com/oauth/callback"]


async def test_an_mcp_entry_is_found_by_its_url_after_the_agents() -> None:
    manual = {"authorize_url": "https://login.example.com/authorize",
              "token_url": "https://login.example.com/token", "client_id": "app",
              "scope": "read"}
    await create(entry("tickets", "mcp", {"url": MCP_URL, "auth_mode": "oauth2",
                                          "oauth": manual},
                       secret={"client_secret": SECRET}))
    key = oauth2.normalize_mcp_url(MCP_URL)
    assert await oauth2.find_oauth_spec(key) == {**manual, "client_secret": SECRET}
    # An admin agent on the same URL wins (its spec is the one already used).
    agent_oauth = {"dcr": True}
    async with SessionLocal() as s:
        await upsert_agent(s, name="tickets-agent", description="d", instructions="i",
                           mcp_servers=[{"url": MCP_URL, "auth_mode": "oauth2",
                                         "oauth": agent_oauth}])
    assert await oauth2.find_oauth_spec(key) == agent_oauth


async def test_a_dcr_mcp_entry_hands_out_its_marker() -> None:
    await create(entry("tickets", "mcp", {"url": MCP_URL, "auth_mode": "oauth2",
                                          "oauth": {"dcr": True}}))
    assert await oauth2.find_oauth_spec(oauth2.normalize_mcp_url(MCP_URL)) == {"dcr": True}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
async def statuses(user: str = ALICE) -> dict[str, tuple[str, str, str | None]]:
    async with SessionLocal() as s:
        items = await signin.user_items(s, user, advanced=True, owner=user)
    return {i["slug"]: (i["kind"], i["status"], i["account"]) for i in items}


async def enable(user: str, row: Connector) -> None:
    async with SessionLocal() as s:
        await cs.set_user_enabled(s, user, row.id, True, advanced=True)


async def test_status_of_a_personal_entry() -> None:
    m = await create(mail(allow_send=True))
    key = cs.sign_in_key_of(m)
    assert (await statuses())["work_mail"] == ("personal", "not_enabled", None)
    await enable(ALICE, m)
    assert (await statuses())["work_mail"] == ("personal", "needs_sign_in", None)
    await token(ALICE, key, scope="Mail.ReadWrite Mail.Send User.Read openid profile")
    async with SessionLocal() as s:
        await signin.store_account_label(s, ALICE, key, "alice@example.com")
    assert (await statuses())["work_mail"] == ("personal", "connected", "alice@example.com")
    # Refreshable counts as connected; a refresh keeps the label.
    await token(ALICE, key, scope="Mail.ReadWrite Mail.Send User.Read", expired=True)
    assert (await statuses())["work_mail"] == ("personal", "connected", "alice@example.com")
    assert (await token_row(ALICE, key)).account_label == "alice@example.com"
    await token(BOB, key, expired=True, refresh=None)
    assert (await statuses(BOB))["work_mail"] == ("personal", "not_enabled", None)
    await enable(BOB, m)
    assert (await statuses(BOB))["work_mail"] == ("personal", "sign_in_expired", None)


async def test_needs_consent_only_for_a_non_empty_scope_that_lacks_one() -> None:
    m = await create(mail(allow_send=True))
    key = cs.sign_in_key_of(m)
    await enable(ALICE, m)
    await token(ALICE, key, scope="Mail.ReadWrite User.Read")
    assert (await statuses())["work_mail"][1] == "needs_consent"
    # Empty or absent stored scope: nothing to judge.
    await token(ALICE, key, scope="")
    assert (await statuses())["work_mail"][1] == "connected"
    await token(ALICE, key, scope=None)
    assert (await statuses())["work_mail"][1] == "connected"
    # Graph's resource prefix and case; the OpenID scopes are often not echoed.
    await token(ALICE, key, scope="https://graph.microsoft.com/mail.readwrite "
                                  "https://graph.microsoft.com/Mail.Send User.Read")
    assert (await statuses())["work_mail"][1] == "connected"
    # A calendar entry on the same sign-in that the token was not asked for.
    c = await create(calendar())
    await enable(ALICE, c)
    got = await statuses()
    assert got["work_mail"][1] == "connected" and got["calendar"][1] == "needs_consent"


MS_KEY = signin.MICROSOFT_PREFIX + "0123456789abcdef"
GOOGLE_KEY = signin.GOOGLE_PREFIX + "0123456789abcdef"


def test_a_wider_graph_grant_serves_a_narrower_want() -> None:
    for granted, needed in (
            ("Calendars.ReadWrite User.Read", ("Calendars.Read", "User.Read")),
            ("https://graph.microsoft.com/calendars.readwrite User.Read",
             ("Calendars.Read", "User.Read")),
            ("Calendars.ReadWrite.Shared", ("Calendars.Read.Shared",)),
            ("Calendars.Read", ("Calendars.Read",))):
        assert not signin.lacks_consent(granted, needed, server_key=MS_KEY), granted


def test_a_narrower_graph_grant_does_not_serve_a_wider_want() -> None:
    for granted, needed in (
            ("Calendars.Read User.Read", ("Calendars.ReadWrite",)),
            ("Calendars.Read.Shared", ("Calendars.ReadWrite.Shared",)),
            # Only the exact suffix rule: no other inference.
            ("Mail.ReadWrite", ("Calendars.Read",)),
            ("Calendars.ReadWrite.Shared", ("Calendars.Read",)),
            ("Calendars.ReadWrite", ("Calendars.Read.Shared",)),
            ("Calendars.ReadWrite", ("Calendars.ReadBasic",)),
            ("Calendars.ReadWriteX", ("Calendars.Read",))):
        assert signin.lacks_consent(granted, needed, server_key=MS_KEY), (granted, needed)


def test_a_readwrite_all_grant_serves_a_read_all_want() -> None:
    granted = "Files.ReadWrite.All Sites.Read.All User.Read"
    assert not signin.lacks_consent(granted, ("Files.Read.All",), server_key=MS_KEY)
    assert not signin.lacks_consent("https://graph.microsoft.com/files.readwrite.all",
                                    ("Files.Read.All",), server_key=MS_KEY)
    assert signin.lacks_consent(granted, ("Files.Read.All",), server_key=GOOGLE_KEY)
    assert signin.lacks_consent(granted, ("Files.Read.All",))
    # Never the other way round, nor across the .All boundary.
    for have, want in (("Files.Read.All", "Files.ReadWrite.All"),
                       ("Files.ReadWrite", "Files.Read.All"),
                       ("Files.ReadWrite.All", "Files.Read"),
                       ("Sites.ReadWrite.All", "Files.Read.All")):
        assert signin.lacks_consent(have, (want,), server_key=MS_KEY), (have, want)


def test_the_wider_grant_rule_is_for_microsoft_keys_only() -> None:
    granted, needed = "Calendars.ReadWrite", ("Calendars.Read",)
    for key in (GOOGLE_KEY, None, "https://mcp.example.com/mcp"):
        assert signin.lacks_consent(granted, needed, server_key=key), key
    assert signin.lacks_consent(granted, needed)


async def test_a_writing_sign_in_reads_connected_on_a_read_only_calendar() -> None:
    c = await create(calendar(allow_write=False))
    key = cs.sign_in_key_of(c)
    await enable(ALICE, c)
    await token(ALICE, key,
                scope="Calendars.ReadWrite Calendars.ReadWrite.Shared User.Read")
    assert (await statuses())["calendar"][1] == "connected"
    await token(ALICE, key, scope="Mail.ReadWrite Calendars.Read.Shared User.Read")
    assert (await statuses())["calendar"][1] == "needs_consent"


async def test_teams_channel_reads_need_their_own_consent() -> None:
    t = await create(teams())
    key = cs.sign_in_key_of(t)
    await enable(ALICE, t)
    await token(ALICE, key, scope="User.Read Team.ReadBasic.All Channel.ReadBasic.All")
    assert (await statuses())["teams"][1] == "needs_consent"
    # Channel reads switched off: the same token is enough.
    async with SessionLocal() as s:
        row = await cs.get_connector(s, t.id)
        body = {"name": row.name, "description": row.description, "enabled": True,
                "audience": row.audience,
                "config": {**json.loads(row.config_json), "allow_channel_read": False}}
        await cs.update_connector(s, t.id, body, principal=ADMIN)
    assert (await statuses())["teams"][1] == "connected"


async def test_an_upload_sign_in_reads_connected_on_a_read_only_sharepoint_entry() -> None:
    f = await create(files())
    key = cs.sign_in_key_of(f)
    await enable(ALICE, f)
    await token(ALICE, key, scope="User.Read Sites.Read.All Files.ReadWrite.All")
    assert (await statuses())["files"][1] == "connected"
    await token(ALICE, key, scope="User.Read Sites.Read.All")
    assert (await statuses())["files"][1] == "needs_consent"


async def test_status_of_the_other_kinds() -> None:
    sso = await create(entry("sso", "mcp", {"url": MCP_URL, "auth_mode": "jwt"}))
    shared = await create(entry("shared_one", "mcp", {
        "url": MCP_URL, "auth_mode": "destination", "destination": "D"}))
    sso_dest = await create(entry("sso_dest", "mcp", {
        "url": MCP_URL, "auth_mode": "destination", "destination": "D", "user_context": True}))
    async with SessionLocal() as s:
        await upsert_agent(s, name="notes", description="d", instructions="i",
                           mcp_servers=[{"url": "builtin:sapnotes", "auth_mode": "none"}])
    tools = await create(entry("notes_tools", "agent_tools", {"agent": "notes"}))
    for row in (sso, shared, sso_dest, tools):
        await enable(ALICE, row)
    got = await statuses()
    assert got["sso"] == ("single_sign_on", "single_sign_on", None)
    assert got["shared_one"] == ("shared", "shared", None)
    assert got["sso_dest"] == ("single_sign_on", "single_sign_on", None)
    assert got["notes_tools"] == ("agent_tools", "agent_tools", None)


async def test_the_item_shape_and_shared_sign_in() -> None:
    m = await create(mail())
    c = await create(calendar())
    g = await create(gmail())
    await create(mail("hidden", enabled=False))
    async with SessionLocal() as s:
        items = {i["id"]: i for i in await signin.user_items(s, ALICE, advanced=False, owner=ALICE)}
    assert set(items) == {m.id, c.id, g.id}
    assert items[m.id] == {
        "id": m.id, "slug": "work_mail", "type": "outlook_mail",
        "connector_type": "outlook_mail", "name": "Work Mail",
        "description": "", "audience": "everyone", "kind": "personal", "enabled": False,
        "status": "not_enabled", "account": None, "shares_sign_in": [c.id]}
    assert items[c.id]["shares_sign_in"] == [m.id]
    assert items[g.id]["shares_sign_in"] == []


async def test_advanced_entries_are_listed_for_advanced_callers_only() -> None:
    await create(mail())
    adv = await create(calendar(audience="advanced"))
    async with SessionLocal() as s:
        basic = await signin.user_items(s, ALICE, advanced=False, owner=ALICE)
        dev = await signin.user_items(s, ALICE, advanced=True, owner=ALICE)
    assert adv.id not in {i["id"] for i in basic}
    assert adv.id in {i["id"] for i in dev}
    # shares_sign_in names only what the caller may see.
    assert all(adv.id not in i["shares_sign_in"] for i in basic)


# ---------------------------------------------------------------------------
# The account label
# ---------------------------------------------------------------------------
def graph(answer: Any, status: int = 200, seen: list | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(status, json=answer)
    return httpx.MockTransport(handler)


async def test_the_label_from_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    m = await create(mail())
    key = cs.sign_in_key_of(m)
    await token(ALICE, key)
    seen: list[httpx.Request] = []
    monkeypatch.setattr(signin, "HTTP_TRANSPORT", graph(
        {"mail": "alice@example.com", "userPrincipalName": "alice@contoso.example"}, seen=seen))
    await signin.record_account_label(ALICE, key)
    assert (await token_row(ALICE, key)).account_label == "alice@example.com"
    request = seen[0]
    assert str(request.url) == (
        "https://graph.microsoft.com/v1.0/me?%24select=mail%2CuserPrincipalName")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    # No mail: the user principal name.
    monkeypatch.setattr(signin, "HTTP_TRANSPORT", graph(
        {"mail": None, "userPrincipalName": "alice@contoso.example"}))
    await signin.record_account_label(ALICE, key)
    assert (await token_row(ALICE, key)).account_label == "alice@contoso.example"


async def test_the_label_from_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    g = await create(gmail())
    key = cs.sign_in_key_of(g)
    await token(ALICE, key)
    seen: list[httpx.Request] = []
    monkeypatch.setattr(signin, "HTTP_TRANSPORT", graph(
        {"emailAddress": "alice@example.com", "messagesTotal": 3}, seen=seen))
    await signin.record_account_label(ALICE, key)
    assert (await token_row(ALICE, key)).account_label == "alice@example.com"
    assert str(seen[0].url) == "https://gmail.googleapis.com/gmail/v1/users/me/profile"


def test_the_label_is_cleaned_and_cut_in_utf16_units() -> None:
    assert signin.clean_label(" ali\u0000ce\u200b@ex\u2028ample.com\u202e ") == (
        "alice@example.com")
    assert signin.clean_label("\u0001 \u200b") is None
    assert signin.clean_label(None) is None and signin.clean_label(42) is None
    long = "\U0001F600" * 200  # 400 UTF-16 units
    cut = signin.clean_label(long)
    assert cut == "\U0001F600" * 127 and len(cut.encode("utf-16-le")) // 2 == 254
    assert signin.clean_label("a" * 300) == "a" * 255


async def test_a_failed_label_read_clears_it_and_logs_the_class_only(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    m = await create(mail())
    key = cs.sign_in_key_of(m)
    await token(ALICE, key)
    async with SessionLocal() as s:
        await signin.store_account_label(s, ALICE, key, "old@example.com")
    caplog.set_level(logging.INFO)
    for answer, status in ((httpx.ConnectError(f"no route to {TOKEN}"), 200),
                           ({"error": {"message": TOKEN}}, 401),
                           (["not", "an", "object"], 200),
                           ({"mail": 7}, 200)):
        monkeypatch.setattr(signin, "HTTP_TRANSPORT", graph(answer, status))
        await signin.record_account_label(ALICE, key)  # never raises
        assert (await token_row(ALICE, key)).account_label is None
        async with SessionLocal() as s:
            await signin.store_account_label(s, ALICE, key, "old@example.com")
    assert TOKEN not in caplog.text and "alice" not in caplog.text.lower()


async def test_no_label_for_an_mcp_key_or_without_a_token(
        monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    monkeypatch.setattr(signin, "HTTP_TRANSPORT", graph({"mail": "x@example.com"}, seen=seen))
    key = oauth2.normalize_mcp_url(MCP_URL)
    await token(ALICE, key)
    await signin.record_account_label(ALICE, key)
    await signin.record_account_label(ALICE, "connector:microsoft:0000000000000000")
    assert seen == [] and (await token_row(ALICE, key)).account_label is None


# ---------------------------------------------------------------------------
# /oauth/callback records the label and never fails on it
# ---------------------------------------------------------------------------
def callback_app(user: str) -> Any:
    inner = FastAPI()
    inner.include_router(oauth_routes.router)

    async def asgi(scope, receive, send):
        p = current_principal.set(user)
        try:
            await inner(scope, receive, send)
        finally:
            current_principal.reset(p)

    return asgi


async def start_flow(key: str, user: str = ALICE) -> str:
    config = await oauth2.find_oauth_config(key)
    link = await oauth2.begin_authorization(key, config, user_id=user,
                                            base_url="https://app.example.com")
    return parse_qs(urlparse(link).query)["state"][0]


async def test_the_callback_records_the_label(monkeypatch: pytest.MonkeyPatch) -> None:
    m = await create(mail())
    key = cs.sign_in_key_of(m)
    sent: list[dict] = []

    async def fake_post_token(config, data):
        sent.append({"config": config, "data": data})
        return httpx.Response(200, json={"access_token": TOKEN, "refresh_token": "r",
                                         "expires_in": 3600, "scope": "Mail.ReadWrite"})

    monkeypatch.setattr(oauth2, "_post_token", fake_post_token)
    monkeypatch.setattr(signin, "HTTP_TRANSPORT", graph({"mail": "alice@example.com"}))
    state = await start_flow(key)
    async with AsyncClient(transport=ASGITransport(app=callback_app(ALICE)),
                           base_url="http://test") as c:
        r = await c.get("/oauth/callback", params={"code": "the-code", "state": state})
    assert r.status_code == 200, r.text
    assert sent[0]["config"].client_secret == SECRET
    assert sent[0]["config"].token_url.startswith("https://login.microsoftonline.com/")
    row = await token_row(ALICE, key)
    assert row.access_token == TOKEN and row.account_label == "alice@example.com"


async def test_a_failing_label_never_fails_the_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    m = await create(mail())
    key = cs.sign_in_key_of(m)

    async def fake_post_token(config, data):
        return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 3600})

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(oauth2, "_post_token", fake_post_token)
    monkeypatch.setattr(signin, "record_account_label", broken)
    state = await start_flow(key)
    async with AsyncClient(transport=ASGITransport(app=callback_app(ALICE)),
                           base_url="http://test") as c:
        r = await c.get("/oauth/callback", params={"code": "c", "state": state})
    assert r.status_code == 200 and (await token_row(ALICE, key)).access_token == TOKEN


async def test_a_callback_by_another_user_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    m = await create(mail())
    key = cs.sign_in_key_of(m)
    called: list[Any] = []

    async def fake_post_token(config, data):
        called.append(data)
        return httpx.Response(200, json={"access_token": TOKEN})

    monkeypatch.setattr(oauth2, "_post_token", fake_post_token)
    state = await start_flow(key, ALICE)
    async with AsyncClient(transport=ASGITransport(app=callback_app(BOB)),
                           base_url="http://test") as c:
        r = await c.get("/oauth/callback", params={"code": "c", "state": state})
    assert r.status_code == 400 and "does not belong" in r.text
    assert called == [] and await token_row(BOB, key) is None
    assert await token_row(ALICE, key) is None


async def test_no_token_or_secret_in_an_item() -> None:
    m = await create(mail())
    await enable(ALICE, m)
    await token(ALICE, cs.sign_in_key_of(m))
    async with SessionLocal() as s:
        items = await signin.user_items(s, ALICE, advanced=True, owner=ALICE)
    text = json.dumps(items)
    assert TOKEN not in text and SECRET not in text and "refresh-value" not in text
    async with SessionLocal() as s:
        assert (await s.execute(select(McpOAuthToken))).first() is not None


def test_the_token_owner_is_the_raw_principal_when_it_fits() -> None:
    from agents.webchat import store

    def owner_and_row(principal: str | None) -> tuple[str | None, str]:
        tok = current_principal.set(principal)
        try:
            return signin.token_owner(), store.caller()
        finally:
            current_principal.reset(tok)

    # Equal up to 255 characters.
    for principal in (ALICE, "a" * 255):
        assert owner_and_row(principal) == (principal, principal)
    # A principal that looks like a digest key: raw for tokens, hashed for rows.
    owner, row = owner_and_row("sha256:abc")
    assert owner == "sha256:abc" and row != owner
    # Too long for the token column (counted in UTF-16 units): no owner at all.
    owner, row = owner_and_row("a" * 256)
    assert owner is None and row.startswith("sha256:")
    for principal in ("\U0001F600" * 128, "a" * 254 + "\U0001F600"):
        assert owner_and_row(principal)[0] is None  # 256 units, though 255 or fewer characters
    assert owner_and_row(None)[0] is None and owner_and_row("")[0] is None


async def test_the_connector_part_names_the_type() -> None:
    m = await create(mail())
    assert signin.connector_part(m, "needs_sign_in") == {
        "connector_id": m.id, "name": "Work Mail", "status": "needs_sign_in",
        "connector_type": "outlook_mail"}
