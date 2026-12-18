"""``builtin:sharepoint`` as a registered built-in: factory, storage, the
save-time gate, credential health, and that an ABAP Assistant session never
gets its tools.

The entry decides what an agent may read, so three things are pinned here on
top of "it is accepted": a refusal never repeats what the admin typed, a pin
is stored in exactly the form that was checked (never repaired on the way),
and the row holds only the entry's own keys.

Run:  python -m pytest tests/test_sharepoint_registration.py
"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
os.environ.pop("MCP_URL_ALLOWLIST", None)
for _var in ("DESTINATION_CLIENT_ID", "DESTINATION_CLIENT_SECRET",
             "DESTINATION_URI", "DESTINATION_TOKEN_URL", "DESTINATION_UAA_URL"):
    os.environ.pop(_var, None)

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from agents.destination import Destination, DestinationError  # noqa: E402
from tests.sharepoint_helpers import PINS, VIEWS  # noqa: E402

URL = "builtin:sharepoint"
DEST = {"destination": "GRAPH", **PINS, "views": VIEWS}
TOKEN_URL = "https://login.example.com/tenant/oauth2/v2.0/token"
APP_ONLY = {"client_id": "cid", "client_secret": "s3cret-Value_1",
            "token_url": TOKEN_URL,
            "scope": "https://graph.example.com/.default", **PINS, "views": VIEWS}
# Never part of an answer or a log line: what a refused entry carried. Upper
# case and punctuation keep it from being a legal view name, site or status.
SECRET = "S3cr3t_Zx9!tok"


# --- factory ----------------------------------------------------------------

def test_sharepoint_is_a_known_builtin():
    from agents.builtins import BUILTIN_URLS, is_builtin_url

    assert URL in BUILTIN_URLS
    assert is_builtin_url("BUILTIN:SharePoint")


def test_the_factory_builds_it_and_names_the_server_without_a_binding():
    from agents.builtins import build_builtin_toolset

    toolset = build_builtin_toolset(URL, APP_ONLY, "app_only")
    assert set(toolset.tools) == {"read_table", "read_calendar"}
    with pytest.raises(DestinationError, match=f"{URL}: no destination service binding"):
        build_builtin_toolset(URL, DEST, "destination")
    with pytest.raises(ValueError, match="requires a 'destination'"):
        build_builtin_toolset(URL, {**PINS, "views": VIEWS}, "destination")


@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
def test_the_factory_refuses_user_context_in_both_modes(mode, block):
    from agents.builtins import build_builtin_toolset

    with pytest.raises(ValueError, match="no per-user mode"):
        build_builtin_toolset(URL, {**block, "user_context": True}, mode)


# --- storage ----------------------------------------------------------------

def test_storage_keeps_exactly_the_entrys_own_keys_on_a_destination():
    from agents.db import _clean_oauth

    posted = {**DEST, "destination": " GRAPH ", "user_context": False, "allow_send": True,
              "allow_comment": True, "allow_write": True, "services": ["s"],
              "mailbox": "a@example.com", "team": "t", "client_id": "cid",
              "client_secret": "hunter2", "theme": {"band": "#000000"},
              "lookback": "2d", "recipients": "a@example.com", "something": "else"}
    assert _clean_oauth(posted, "destination", None, url=URL) == {
        "destination": "GRAPH", **PINS, "views": VIEWS}


def test_storage_on_app_only_keeps_the_credential_and_preserves_a_blank_secret():
    from agents.db import _clean_oauth

    stored = _clean_oauth({**APP_ONLY, "mailbox": "a@example.com", "allow_send": True,
                           "user_context": False, "destination": "GRAPH", "team": "t",
                           "lookback": "2d", "recipients": "a@example.com"},
                          "app_only", None, url="Builtin:SharePoint/")
    assert stored == APP_ONLY
    again = _clean_oauth({**APP_ONLY, "client_secret": ""}, "app_only", stored, url=URL)
    assert again == APP_ONLY


def _bad_views() -> list[tuple[str, Any]]:
    """Refused ``views`` values, each carrying SECRET where an admin could
    have typed something, with the field the refusal must name."""
    def planning(**change: Any) -> dict[str, Any]:
        views = copy.deepcopy(VIEWS)
        views["planning"].update(change)
        return views

    def team(**change: Any) -> dict[str, Any]:
        views = copy.deepcopy(VIEWS)
        views["team"].update(change)
        return views

    p = "oauth.views.planning"
    return [
        ("oauth.views", None),
        ("oauth.views", {}),
        ("oauth.views", {SECRET: VIEWS["team"]}),
        ("oauth.views.team", {"team": SECRET}),
        ("oauth.views.team.kind", {"team": {"kind": SECRET}}),
        ("oauth.views.team", team(**{SECRET: 1})),
        ("oauth.views.team", team(sheet=SECRET)),
        ("oauth.views.team.table", team(table=SECRET)),
        ("oauth.views.team.columns", team(columns=["a\n" + SECRET])),
        ("oauth.views.team.columns", team(columns=[SECRET, SECRET])),
        ("oauth.views.team.columns", team(columns=SECRET)),
        (p, planning(**{SECRET: SECRET})),
        (f"{p}.sheet", planning(sheet=SECRET + "[")),
        (f"{p}.sheet", planning(sheet="{year}{year}" + SECRET)),
        (f"{p}.date_row", planning(date_row=0)),
        (f"{p}.date_row", planning(date_row=SECRET)),
        (f"{p}.first_row", planning(first_row=True)),
        (f"{p}.first_date_column", planning(first_date_column="4" + SECRET)),
        (f"{p}.labels", planning(labels={"member": "A", SECRET: "B"})),
        (f"{p}.labels.member", planning(labels={"member": SECRET})),
        (f"{p}.kinds", planning(kinds=None)),
        (f"{p}.kinds", planning(kinds=["a\u2028" + SECRET])),
        (f"{p}.kinds", planning(kinds=[SECRET, SECRET])),
        (f"{p}.stop_at", planning(stop_at=SECRET * 10)),
        (f"{p}.codes", planning(codes={"H": SECRET + " x"})),
        (f"{p}.codes", planning(codes={SECRET * 2: "available"})),
        (f"{p}.codes", planning(codes={"H": "unmapped", SECRET: SECRET})),
        (f"{p}.lookup", planning(lookup={"view": "team", "on": "Name", "add": ["ID"],
                                         SECRET: 1})),
        (f"{p}.lookup.view", planning(lookup={"view": SECRET, "on": "Name", "add": ["ID"]})),
        (f"{p}.lookup", planning(lookup={"view": "team", "on": SECRET, "add": ["ID"]})),
        (f"{p}.lookup", planning(lookup={"view": "team", "on": "Name", "add": [SECRET]})),
        (f"{p}.lookup.add", planning(lookup={"view": "team", "on": "Name",
                                             "add": ["ID", "Status"]})),
        (f"{p}.conflict.kind", planning(conflict={"kind": SECRET, "against": "Presence",
                                                  "when": ["unavailable"]})),
        (f"{p}.conflict.when", planning(conflict={"kind": "Guard", "against": "Presence",
                                                  "when": [SECRET]})),
    ]


BAD_VIEWS = _bad_views()
# A pin that is refused, with SECRET in it. Each would be accepted or changed
# by a cleaner that trims, stringifies or normalises before the check.
BAD_PINS: list[tuple[str, Any]] = [
    ("site", ""),
    ("site", "https://example.sharepoint.com/sites/" + SECRET),
    ("site", "example.sharepoint.com:/sites/" + SECRET),
    ("site", PINS["site"] + " "),
    ("site", " " + PINS["site"]),
    ("library", ""),
    ("library", SECRET + "/x"),
    ("library", "Documents "),
    ("library", "Documénts" + SECRET),
    ("path", ""),
    ("path", "Team/" + SECRET + ".docx"),
    ("path", "Team/../" + SECRET + ".xlsx"),
    ("path", PINS["path"] + " "),
    ("path", "\t" + PINS["path"]),
    ("path", "Team/Planning é " + SECRET.replace("!", "") + ".xlsx"),
]


@pytest.mark.parametrize("field, value", BAD_VIEWS)
@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
def test_storage_refuses_a_bad_view_without_the_value(mode, block, field, value):
    from agents.db import _clean_oauth

    with pytest.raises(ValueError) as refused:
        _clean_oauth({**block, "views": value}, mode, None, url=URL)
    assert str(refused.value).startswith(field + ":"), str(refused.value)
    assert SECRET not in str(refused.value)


@pytest.mark.parametrize("key, value", BAD_PINS + [
    ("site", 5), ("library", ["Documents"]), ("path", {"x": SECRET}), ("path", None),
])
@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
def test_storage_refuses_a_pin_that_is_not_in_its_exact_form(mode, block, key, value):
    from agents.db import _clean_oauth

    with pytest.raises(ValueError) as refused:
        _clean_oauth({**block, key: value}, mode, None, url=URL)
    assert str(refused.value).startswith(f"oauth.{key}:"), str(refused.value)
    assert SECRET not in str(refused.value)


def test_storage_refuses_the_wrong_mode_and_a_missing_destination():
    from agents.db import _clean_oauth

    for mode in ("oauth2", "jwt", "none", "session"):
        with pytest.raises(ValueError, match="^builtin:sharepoint requires auth_mode"):
            _clean_oauth(DEST, mode, None, url=URL)
    for block in ({**PINS, "views": VIEWS}, {**DEST, "destination": "  "},
                  {**DEST, "destination": {"name": SECRET}}, None, SECRET):
        with pytest.raises(ValueError) as refused:
            _clean_oauth(block, "destination", None, url=URL)
        assert str(refused.value).startswith("destination server requires")
        assert SECRET not in str(refused.value)
    for missing in ("client_id", "client_secret", "token_url"):
        block = {k: v for k, v in APP_ONLY.items() if k != missing}
        with pytest.raises(ValueError, match="^client_credentials server requires"):
            _clean_oauth(block, "app_only", None, url=URL)


def test_storage_stores_the_checked_form_of_the_views_never_the_raw_one():
    from agents.db import _clean_oauth
    from agents.sharepoint_views import clean_views

    raw = copy.deepcopy(VIEWS)
    raw["planning"]["sheet"] = "  {year} "
    raw["planning"]["stop_at"] = " Summary "
    raw["team"]["columns"] = [" Name", "Team ", "ID"]
    stored = _clean_oauth({**DEST, "views": raw}, "destination", None, url=URL)
    assert stored["views"] == VIEWS != raw
    assert stored["views"] == clean_views(raw)
    # Stable: what an edit reads back and posts again is stored unchanged.
    assert _clean_oauth(stored, "destination", None, url=URL) == stored
    # And not the caller's objects: a later change of the posted block
    # cannot reach what was checked.
    assert stored["views"] is not raw and stored["views"]["team"] is not raw["team"]


def test_other_servers_store_what_they_did_before():
    from agents.db import _clean_oauth

    teams = _clean_oauth({"destination": "D", "team": "t", **PINS, "views": VIEWS},
                         "destination", None, url="builtin:teams")
    assert teams == {"destination": "D", "team": "t", "allow_send": False}
    outlook = _clean_oauth({**APP_ONLY, "mailbox": "a@example.com"}, "app_only", None,
                           url="builtin:outlook")
    assert set(outlook) == {"client_id", "client_secret", "token_url", "scope",
                            "mailbox", "allow_send"}


# --- admin gate -------------------------------------------------------------

def _payload(mode: str = "destination", url: str = URL, **oauth):
    from agents.admin import McpServerPayload

    return McpServerPayload(url=url, auth_mode=mode, oauth=oauth)


def _refusal(mode: str, block: dict[str, Any], url: str = URL) -> str:
    with pytest.raises(ValidationError) as refused:
        _payload(mode, url, **block)
    # `errors()` without input, as the 422 handler answers; `str()` of a
    # pydantic error quotes the input by design.
    errors = refused.value.errors(include_input=False, include_context=False,
                                  include_url=False)
    text = " | ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in errors)
    assert SECRET not in text
    return text


@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
def test_admin_hands_storage_exactly_the_block_it_checked(mode, block):
    from agents.db import prepare_servers

    payload = _payload(mode, **block)
    seen = payload.oauth.to_config()
    assert seen == block
    primary, extras, oauth_json = prepare_servers(
        [{"url": payload.url, "auth_mode": payload.auth_mode, "oauth": seen}], None)
    stored = json.loads(oauth_json)
    assert primary == {"url": URL, "auth_mode": mode} and extras == []
    assert set(stored) == set(seen)
    for key in seen:
        assert stored[key] == seen[key], key


def test_admin_needs_no_mailbox_on_app_only():
    assert "mailbox" not in _payload("app_only", **APP_ONLY).oauth.to_config()


def test_admin_passes_the_views_on_in_their_checked_form():
    raw = copy.deepcopy(VIEWS)
    raw["planning"]["sheet"] = " {year} "
    assert _payload(**{**DEST, "views": raw}).oauth.to_config()["views"] == VIEWS


@pytest.mark.parametrize("mode, change, message", [
    ("jwt", {}, "requires auth_mode=destination"),
    ("oauth2", {}, "requires auth_mode=destination"),
    ("none", {}, "requires auth_mode=destination"),
    ("session", {}, "requires auth_mode=destination"),
    ("destination", {"user_context": True}, "oauth.user_context"),
    ("destination", {"user_context": "true"}, "oauth.user_context"),
    ("app_only", {"user_context": True}, "oauth.user_context"),
    ("destination", {"destination": ""}, "requires oauth.destination"),
    ("destination", {"destination": SECRET}, "oauth.destination must be"),
    ("destination", {"client_id": "c"}, "stores no credential"),
    ("destination", {"dcr": True}, "oauth.site"),
    ("app_only", {"client_id": ""}, "requires oauth.client_id"),
    ("app_only", {"token_url": ""}, "requires oauth.token_url"),
    ("app_only", {"token_url": "http://login.example.com/" + SECRET}, "oauth.token_url"),
])
def test_admin_refuses_by_field_and_never_repeats_a_value(mode, change, message):
    base = APP_ONLY if mode == "app_only" else DEST
    assert message in _refusal(mode, {**base, **change})


@pytest.mark.parametrize("key, value", BAD_PINS + [
    ("site", 5), ("library", ["Documents"]), ("path", {"x": SECRET}),
    ("path", "x" * 500 + SECRET),
])
@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
def test_admin_refuses_a_pin_that_is_not_in_its_exact_form(mode, block, key, value):
    assert f"oauth.{key}" in _refusal(mode, {**block, key: value})


@pytest.mark.parametrize("field, value", BAD_VIEWS + [("oauth.views", [SECRET]),
                                                     ("oauth.views", SECRET)])
@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
def test_admin_refuses_a_bad_view_by_field(mode, block, field, value):
    assert field in _refusal(mode, {**block, "views": value})


def test_the_pins_and_views_belong_to_this_entry_only():
    for key, value in (("site", PINS["site"]), ("library", "Documents"),
                       ("path", PINS["path"]), ("views", VIEWS)):
        text = _refusal("destination", {"destination": "D", "team": "t", key: value},
                        url="builtin:teams")
        assert "belong to a builtin:sharepoint entry only" in text
    _payload(url="builtin:teams", destination="D", team="t")


# --- over HTTP: the answer and the log ---------------------------------------

@pytest.fixture
async def client():
    import app as app_module
    from agents.db import init_db

    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c


def _agent(name: str, mode: str, oauth: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": "d", "instructions": "i",
            "mcp_servers": [{"url": URL, "auth_mode": mode, "oauth": oauth}]}


def _marked(mode: str) -> dict[str, Any]:
    """An entry with SECRET in every field an admin types."""
    views = copy.deepcopy(VIEWS)
    views["team"].update(table=SECRET, columns=[SECRET])
    views["planning"].update(
        sheet=SECRET + "[", first_date_column=SECRET, labels={"member": SECRET},
        kinds=[SECRET], stop_at=SECRET * 10, codes={SECRET: SECRET},
        lookup={"view": SECRET, "on": SECRET, "add": [SECRET]},
        conflict={"kind": SECRET, "against": SECRET, "when": [SECRET]})
    views[SECRET] = {"kind": SECRET}
    block: dict[str, Any] = {
        "site": "example.sharepoint.com:/sites/" + SECRET, "library": SECRET + "/x",
        "path": "Team/" + SECRET + ".docx", "views": views,
        "mailbox": SECRET, "team": SECRET, SECRET: SECRET,
    }
    if mode == "destination":
        block["destination"] = SECRET
    else:
        block.update(client_id=SECRET, client_secret=SECRET,
                     token_url="http://login.example.com/" + SECRET, scope=SECRET)
    return block


def _assert_refused_clean(r, caplog) -> str:
    assert r.status_code in (400, 422), r.text
    assert SECRET not in r.text
    for key, value in r.headers.items():
        assert SECRET not in key and SECRET not in value
    assert SECRET not in caplog.text
    if r.status_code == 422:
        for item in r.json()["detail"]:
            assert set(item) == {"loc", "msg", "type"}, item
    return r.text


@pytest.mark.parametrize("mode", ["destination", "app_only"])
async def test_a_refused_entry_is_never_echoed_field_after_field(client, caplog, mode):
    """SECRET in every field; then one field after the other is made valid,
    so each later rule refuses with the marker still in what follows it."""
    caplog.set_level(logging.DEBUG)
    good = dict(DEST if mode == "destination" else APP_ONLY)
    marked = _marked(mode)
    # The order the gate refuses in; the credential itself (client id, secret,
    # scope) is free text and made valid with the last step.
    order = ["views", "site", "library", "path",
             "destination" if mode == "destination" else "token_url"]
    seen = set()
    for fixed in range(len(order)):
        block = {**marked, **{k: good[k] for k in order[:fixed]}}
        r = await client.post("/admin/api/agents", json=_agent(f"sp-{mode}", mode, block))
        seen.add(_assert_refused_clean(r, caplog))
    assert len(seen) == len(order), seen  # one rule per step, not one early refusal
    # Only keys the entry does not have are left marked: accepted and dropped.
    stray = {k: v for k, v in marked.items() if k not in good and k not in order}
    assert stray
    r = await client.post("/admin/api/agents", json=_agent(f"sp-{mode}", mode,
                                                           {**stray, **good}))
    assert r.status_code in (200, 201), r.text
    assert SECRET not in r.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize("field, value", BAD_VIEWS)
async def test_a_refused_view_is_never_echoed_over_http(client, caplog, field, value):
    caplog.set_level(logging.DEBUG)
    r = await client.post("/admin/api/agents",
                          json=_agent("sp-view", "destination", {**DEST, "views": value}))
    assert field in _assert_refused_clean(r, caplog)


@pytest.mark.parametrize("key, value", BAD_PINS)
async def test_a_refused_pin_is_never_echoed_over_http(client, caplog, key, value):
    caplog.set_level(logging.DEBUG)
    r = await client.post("/admin/api/agents",
                          json=_agent("sp-pin", "app_only", {**APP_ONLY, key: value}))
    assert f"oauth.{key}" in _assert_refused_clean(r, caplog)


@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
async def test_a_saved_entry_holds_what_the_gate_saw_and_shows_no_secret(
    client, caplog, mode, block
):
    from agents.db import SessionLocal, get_agent_by_name

    caplog.set_level(logging.DEBUG)
    # The SQLite driver's own DEBUG lines print every bound parameter, the
    # stored row included: a property of that driver's debug log for every
    # credential in the database, not of this entry.
    caplog.set_level(logging.INFO, logger="aiosqlite")
    name = f"sp-saved-{mode}"
    posted = {**block, "mailbox": "a@example.com", "allow_send": True, "team": "t"}
    r = await client.post("/admin/api/agents", json=_agent(name, mode, posted))
    assert r.status_code in (200, 201), r.text
    async with SessionLocal() as session:
        row = await get_agent_by_name(session, name)
        (server,) = row.mcp_servers
    assert server == {"url": URL, "auth_mode": mode, "oauth": block}
    secret = APP_ONLY["client_secret"]
    assert secret not in r.text and secret not in caplog.text
    listed = await client.get("/admin/api/agents")
    assert listed.status_code == 200 and secret not in listed.text
    (answered,) = [a for a in listed.json() if a["name"] == name]
    shown = answered["mcp_servers"][0]["oauth"]
    assert shown["views"] == VIEWS and {k: shown[k] for k in PINS} == PINS
    # An edit posts back what it read (blank secret): nothing changes.
    r = await client.put(f"/admin/api/agents/{row.id}", json=_agent(name, mode, shown))
    assert r.status_code == 200, r.text
    async with SessionLocal() as session:
        row = await get_agent_by_name(session, name)
        assert row.mcp_servers == [server]


# --- credential health ------------------------------------------------------

class _Row:
    def __init__(self, name, servers, enabled=True):
        self.name = name
        self.mcp_servers = servers
        self.enabled = enabled


class _NoSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


async def test_credential_health_reports_the_sharepoint_destination(monkeypatch):
    import agents.admin as admin
    import agents.destination as dest_mod
    from agents.destination import DestinationServiceConfig

    rows = [_Row("Sync", [{"url": URL, "auth_mode": "destination", "oauth": DEST}])]
    monkeypatch.setattr(admin, "SessionLocal", lambda: _NoSession())

    async def fake_list_agents(session):
        return rows

    monkeypatch.setattr(admin, "list_agents", fake_list_agents)
    (unbound,) = await admin._destination_health()
    assert unbound["state"] == "unbound" and unbound["destination"] == "GRAPH"

    monkeypatch.setattr(
        dest_mod, "config_from_environment",
        lambda env: DestinationServiceConfig("id", "secret", "https://uaa/oauth/token",
                                             "https://api"),
    )

    class FakeResolverCls:
        def __init__(self, name, config, **kw):
            self.name = name

        async def resolve(self, **kw):
            assert "user_token" not in kw
            return Destination(url="https://graph.example.com",
                               headers={"Authorization": "Bearer s3cr3t"},
                               expires_at=time.monotonic() + 60,
                               auth_type="OAuth2ClientCredentials")

    monkeypatch.setattr(dest_mod, "DestinationResolver", FakeResolverCls)
    (entry,) = await admin._destination_health()
    assert entry["agent"] == "Sync" and entry["server_key"] == URL
    assert entry["state"] == "resolvable" and entry["auth_type"] == "OAuth2ClientCredentials"
    assert entry["user_context"] is False and "warning" not in entry
    text = json.dumps(entry)
    assert "s3cr3t" not in text and "sharepoint.com" not in text and "TeamMembers" not in text


# --- ABAP Assistant ---------------------------------------------------------

@pytest.mark.parametrize("policy", ["change", "diagnose"])
def test_the_tools_are_denied_in_an_abap_assistant_session(policy):
    from agents.ide.readonly import POLICIES, READONLY_POLICY, check_call

    for tool in ("read_table", "read_calendar"):
        assert tool not in READONLY_POLICY
        assert all(tool not in rules for rules in POLICIES.values())
        assert check_call(tool, {"view": "team"}, policy) is not None


# --- fix round 1: storage alone, and the writers that are not the two routes --

@pytest.mark.parametrize("mode, block", [("destination", DEST), ("app_only", APP_ONLY)])
def test_storage_refuses_user_context_true_and_stores_no_false_one(mode, block):
    """The last gate, reached without the payload by a script or a direct
    ``upsert_agent``: "as the signed-in user" is refused, never dropped."""
    from agents.db import _clean_oauth

    with pytest.raises(ValueError) as refused:
        _clean_oauth({**block, "user_context": True, "path": "x/" + SECRET},
                     mode, None, url=URL)
    assert str(refused.value).startswith("oauth.user_context:")
    assert SECRET not in str(refused.value)
    for absent in ({}, {"user_context": False}, {"user_context": None},
                   {"user_context": "true"}, {"user_context": 1}):
        # Only the JSON boolean true means "as the user" (`user_context_of`).
        assert _clean_oauth({**block, **absent}, mode, None, url=URL) == block


@pytest.mark.parametrize("spelling", ["builtin:sharepoint/", "Builtin:SharePoint",
                                      " BUILTIN:SHAREPOINT// "])
def test_storage_stores_the_url_in_the_spelling_the_registry_knows(spelling):
    from agents.builtins import is_builtin_url
    from agents.db import prepare_servers

    primary, extras, oauth_json = prepare_servers(
        [{"url": "https://mcp.example.com/mcp", "auth_mode": "jwt"},
         {"url": spelling, "auth_mode": "destination", "oauth": DEST}], None)
    (entry,) = extras
    assert entry == {"url": URL, "auth_mode": "destination", "oauth": DEST}
    assert is_builtin_url(entry["url"])
    # Every built-in is stored canonical, as the admin payload stores it: a
    # spelling the registry does not know as a built-in would be built as a
    # remote MCP server with this entry's destination.
    primary, _, _ = prepare_servers(
        [{"url": "Builtin:Teams/", "auth_mode": "destination",
          "oauth": {"destination": "D", "team": "t"}}], None)
    assert primary["url"] == "builtin:teams"


def test_a_respelled_entry_keeps_its_stored_secret_on_an_edit():
    from agents.db import prepare_servers

    class _Existing:
        mcp_servers = [{"url": URL, "auth_mode": "app_only", "oauth": APP_ONLY}]

    _, _, oauth_json = prepare_servers(
        [{"url": "Builtin:SharePoint/", "auth_mode": "app_only",
          "oauth": {**APP_ONLY, "client_secret": ""}}], _Existing())
    assert json.loads(oauth_json) == APP_ONLY


@pytest.mark.parametrize("url, mode, oauth", [
    ("builtin:outlook", "destination", {"destination": "D", "mailbox": "a@example.com"}),
    ("builtin:teams", "destination", {"destination": "D", "team": "t"}),
    ("builtin:teams", "app_only", {"client_id": "c", "token_url": TOKEN_URL, "team": "t"}),
])
def test_a_null_pin_means_not_set_on_every_server(url, mode, oauth):
    nulls = {"site": None, "library": None, "path": None, "views": None}
    payload = _payload(mode, url, **oauth, **nulls)
    assert payload.oauth.to_config() == _payload(mode, url, **oauth).oauth.to_config()
    assert not set(nulls) & set(payload.oauth.to_config())
    # On the entry itself a null pin is a missing pin, and still no number.
    assert "oauth.site" in _refusal("destination", {**DEST, "site": None})
    assert "oauth.path" in _refusal("destination", {**DEST, "path": 5})


async def _wipe() -> None:
    from sqlalchemy import delete

    from agents.db import AgentConfig, SessionLocal, SkillConfig

    async with SessionLocal() as session:
        await session.execute(delete(AgentConfig))
        await session.execute(delete(SkillConfig))
        await session.commit()


async def _rows() -> dict[str, list[dict[str, Any]]]:
    from agents.db import SessionLocal, list_agents

    async with SessionLocal() as session:
        return {r.name: r.mcp_servers for r in await list_agents(session)}


def _refused_agents() -> list[dict[str, Any]]:
    """Entries no writer may store, each with SECRET in the credential, a
    pin, a view value and a free-text field."""
    def entry(name: str, **change: Any) -> dict[str, Any]:
        views = copy.deepcopy(VIEWS)
        views["team"]["columns"] = ["Name", "Team", "ID", SECRET]
        block = {**APP_ONLY, "client_secret": SECRET, "views": views,
                 "library": SECRET, **change}
        agent = _agent(name, "app_only", block)
        agent["description"] = "about " + SECRET
        agent["instructions"] = "do " + SECRET
        return agent

    bad_views = copy.deepcopy(VIEWS)
    bad_views["team"]["table"] = SECRET
    return [
        entry("sp-bad-pin", path="Team/" + SECRET + ".xlsx "),
        entry("sp-bad-view", views=bad_views),
        entry("sp-as-user", user_context=True),
    ]


async def test_an_import_refuses_the_entry_and_writes_nothing(client, caplog):
    caplog.set_level(logging.DEBUG)
    await _wipe()
    good = _agent("sp-good", "destination", DEST)
    for bad in _refused_agents():
        for replace in (False, True):
            r = await client.post("/admin/api/import",
                                  json={"agents": [good, bad], "replace": replace})
            assert r.status_code == 422, r.text
            assert SECRET not in r.text and SECRET not in caplog.text
            assert "oauth" in r.text
            # One transaction: not the refused entry, and not its neighbour.
            assert await _rows() == {}
    r = await client.post("/admin/api/import",
                          json={"agents": [good, *_refused_agents()], "replace": True})
    assert r.status_code == 422 and SECRET not in r.text and await _rows() == {}


async def test_export_and_reimport_keep_the_entry_and_its_secret(client, caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.INFO, logger="aiosqlite")  # driver prints bound values
    await _wipe()
    secret = APP_ONLY["client_secret"]
    bundle = {"agents": [_agent("sp-app", "app_only", APP_ONLY),
                         _agent("sp-dest", "destination", DEST)]}
    r = await client.post("/admin/api/import", json=bundle)
    assert r.status_code == 200, r.text
    assert secret not in r.text
    stored = {"sp-app": [{"url": URL, "auth_mode": "app_only", "oauth": APP_ONLY}],
              "sp-dest": [{"url": URL, "auth_mode": "destination", "oauth": DEST}]}
    assert await _rows() == stored

    exported = await client.get("/admin/api/export")
    assert exported.status_code == 200 and secret not in exported.text
    by_name = {a["name"]: a for a in exported.json()["agents"]}
    shown = by_name["sp-app"]["mcp_servers"][0]["oauth"]
    assert shown == {**APP_ONLY, "client_secret": "", "has_client_secret": True}
    assert by_name["sp-dest"]["mcp_servers"][0]["oauth"] == {
        **DEST, "has_client_secret": False}

    # The export, imported again on the same landscape, with and without
    # `replace`: the blank secret keeps the stored one, nothing else moves.
    for replace in (False, True):
        again = {"agents": exported.json()["agents"], "replace": replace}
        r = await client.post("/admin/api/import", json=again)
        assert r.status_code == 200, r.text
        assert await _rows() == stored
    # On a landscape that holds no secret the same bundle is refused by name.
    await _wipe()
    r = await client.post("/admin/api/import", json={"agents": exported.json()["agents"]})
    assert r.status_code == 422 and "client_secret" in r.text and await _rows() == {}
    assert secret not in caplog.text


async def test_a_seed_file_cannot_store_a_refused_entry_and_logs_no_value(
    client, caplog, tmp_path
):
    from agents.admin import seed_from_file_if_empty

    caplog.set_level(logging.DEBUG)
    await _wipe()
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({
        "skills": [{"name": "bad skill!" + SECRET, "description": SECRET, "content": SECRET}],
        "agents": [
            *_refused_agents(),
            # Passes the payload, refused by storage (an unknown skill).
            {**_agent("sp-skill", "destination", DEST), "skills": [SECRET],
             "description": SECRET},
            {"name": SECRET * 20, "description": SECRET},
            SECRET,
        ],
        "workflows": [{"name": "wf", "steps": [{"position": SECRET}], "description": SECRET}],
    }))
    await seed_from_file_if_empty(seed)
    assert await _rows() == {}
    assert SECRET not in caplog.text
    skipped = [r.getMessage() for r in caplog.records if "Skipping invalid seed" in r.getMessage()]
    assert len(skipped) == 7, skipped
    text = "\n".join(skipped)
    # Still useful: which entry, and where it was refused.
    for name in ("sp-bad-pin", "sp-bad-view", "sp-as-user", "sp-skill"):
        assert name in text
    assert "mcp_servers.0" in text and "value_error" in text and "ValueError" in text

    # The same file with one good entry seeds that one and only that one.
    data = json.loads(seed.read_text())
    data["agents"].append(_agent("sp-good", "destination", DEST))
    seed.write_text(json.dumps(data))
    caplog.clear()
    await seed_from_file_if_empty(seed)
    assert await _rows() == {
        "sp-good": [{"url": URL, "auth_mode": "destination", "oauth": DEST}]}
    assert SECRET not in caplog.text


async def test_upsert_agent_alone_refuses_and_cleans_as_storage_does(client):
    """``scripts/import_bundle.py`` and other direct callers reach only the
    storage cleaning: no payload has seen the entry."""
    from agents.db import SessionLocal, upsert_agent

    await _wipe()

    async def write(name: str, url: str, mode: str, oauth: dict[str, Any]) -> None:
        async with SessionLocal() as session:
            await upsert_agent(session, name=name, description="d", instructions="i",
                               mcp_servers=[{"url": url, "auth_mode": mode, "oauth": oauth}])

    for field, block in (
        ("oauth.path:", {**DEST, "path": PINS["path"] + " "}),
        ("oauth.site:", {**DEST, "site": 5}),
        ("oauth.views.team.table:", {**DEST, "views": {"team": {**VIEWS["team"],
                                                                "table": SECRET}}}),
        ("oauth.user_context:", {**DEST, "user_context": True}),
    ):
        with pytest.raises(ValueError) as refused:
            await write("sp-direct", URL, "destination", block)
        assert str(refused.value).startswith(field), str(refused.value)
        assert SECRET not in str(refused.value)
    assert await _rows() == {}

    raw = copy.deepcopy(VIEWS)
    raw["planning"]["sheet"] = " {year} "
    raw["team"]["columns"] = ["Name ", " Team", "ID"]
    await write("sp-direct", "Builtin:SharePoint/", "destination",
                {**DEST, "views": raw, "mailbox": "a@example.com", "allow_send": True})
    assert await _rows() == {
        "sp-direct": [{"url": URL, "auth_mode": "destination", "oauth": DEST}]}


# --- final review: the entry in a real registry build -------------------------

async def _build(agents: dict[str, list[dict[str, Any]]], raw: dict[str, Any] | None = None):
    """A registry build of ``agents`` (name -> servers). ``raw`` replaces the
    stored block of an agent's SharePoint entry after the save, as a row
    written by an older version or by hand would hold it."""
    from pydantic_ai.models.test import TestModel
    from sqlalchemy import select

    from agents import registry as registry_module
    from agents.db import AgentConfig, SessionLocal, init_db, upsert_agent

    await init_db()
    await _wipe()
    async with SessionLocal() as s:
        for name, servers in agents.items():
            await upsert_agent(s, name=name, description="d", instructions="i",
                               mcp_servers=servers)
        await s.commit()
        for name, block in (raw or {}).items():
            row = (await s.execute(
                select(AgentConfig).where(AgentConfig.name == name))).scalar_one()
            assert row.auth_mode == "destination" and row.mcp_url == URL
            row.oauth_json = json.dumps(block)
        await s.commit()
    real_get_model = registry_module.get_model
    registry_module.get_model = lambda *a, **k: TestModel()
    try:
        return await registry_module.build_orchestrator()
    finally:
        registry_module.get_model = real_get_model


async def _tool_names(agent) -> set[str]:
    """The tools of the agent's servers, as a run lists them."""
    from pydantic_ai import RunContext
    from pydantic_ai.models.test import TestModel
    from pydantic_ai.usage import RunUsage

    from agents.ide.readonly import ReadOnlyGuard

    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    names: set[str] = set()
    for toolset in getattr(agent, "_user_toolsets", ()) or ():
        if isinstance(toolset, ReadOnlyGuard):
            names |= set(await toolset.get_tools(ctx))
    return names


SHAREPOINT = {"url": URL, "auth_mode": "destination", "oauth": DEST}
NOTES = {"url": "builtin:sapnotes", "auth_mode": "none"}


@pytest.fixture
def binding(monkeypatch):
    """A destination service binding by name: without one a destination
    entry is refused at build, whatever its block holds. Nothing is called."""
    monkeypatch.setenv("DESTINATION_CLIENT_ID", "cid")
    monkeypatch.setenv("DESTINATION_CLIENT_SECRET", "placeholder")
    monkeypatch.setenv("DESTINATION_URI", "https://destination.example.com")
    monkeypatch.setenv("DESTINATION_TOKEN_URL", "https://login.example.com/oauth/token")


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_a_registry_build_gives_the_agent_the_two_tools():
    build = await _build({"planner": [SHAREPOINT]})
    assert await _tool_names(build.specialists["planner"]) == {"read_table", "read_calendar"}


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_with_a_second_server_the_tools_carry_the_sharepoint_prefix():
    build = await _build({"planner": [SHAREPOINT, NOTES]})
    names = await _tool_names(build.specialists["planner"])
    assert {"sharepoint_read_table", "sharepoint_read_calendar"} <= names
    assert not {"read_table", "read_calendar"} & names
    assert any(n.startswith("sapnotes_") for n in names)


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
@pytest.mark.parametrize("change", [
    {"site": " example.sharepoint.com:/sites/planning"},   # check_pins
    {"views": {"team": {"kind": "table", "table": "TeamMembers", "columns": []}}},
    {"views": {"Team": VIEWS["team"]}},                    # parse_views
    {"user_context": True},
])
async def test_a_stored_block_that_is_refused_costs_only_that_server(change, caplog):
    caplog.set_level(logging.INFO)
    bad = {**DEST, **change}
    build = await _build(
        {"planner": [SHAREPOINT, NOTES], "broken": [SHAREPOINT], "other": [SHAREPOINT]},
        raw={"planner": bad, "broken": bad})
    # The agent keeps its other server and has no SharePoint tool ...
    names = await _tool_names(build.specialists["planner"])
    assert names and not any("read_table" in n or "read_calendar" in n for n in names)
    # ... an agent with nothing else is left out, and the others are built.
    assert "broken" not in build.specialists
    assert await _tool_names(build.specialists["other"]) == {"read_table", "read_calendar"}
    # The refusal is logged with its traceback: field and rule, never a value.
    said = "\n".join(caplog.handler.format(r) for r in caplog.records
                     if r.name.startswith("agents."))
    assert said.count("Failed to create MCP server builtin:sharepoint") == 2
    assert "example.sharepoint.com" not in said and "TeamMembers" not in said


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
async def test_a_retired_build_closes_the_graph_client():
    from agents import registry as registry_module

    build = await _build({"planner": [SHAREPOINT, NOTES]})
    clients = [c.http_client for c in build.mcp_clients
               if "read_table" in getattr(c, "tools", {})]
    assert len(clients) == 1 and not clients[0].is_closed
    registry = registry_module.Registry()
    registry._build = build
    real_get_model = registry_module.get_model
    from pydantic_ai.models.test import TestModel

    registry_module.get_model = lambda *a, **k: TestModel()
    try:
        new = await registry.reload()
    finally:
        registry_module.get_model = real_get_model
    assert clients[0].is_closed
    fresh = [c.http_client for c in new.mcp_clients if "read_table" in getattr(c, "tools", {})]
    assert len(fresh) == 1 and not fresh[0].is_closed
    await fresh[0].aclose()


@pytest.mark.usefixtures("real_agents_and_mcp", "binding")
@pytest.mark.parametrize("servers, tools", [
    ([SHAREPOINT], ("read_table", "read_calendar")),
    ([SHAREPOINT, NOTES], ("sharepoint_read_table", "sharepoint_read_calendar")),
])
async def test_the_guard_of_a_built_agent_denies_the_tools_in_an_assistant_session(
        servers, tools):
    from pydantic_ai import ModelRetry

    from agents.deep import DeepState, WorkspaceScope, current_workspace
    from agents.ide.readonly import ReadOnlyGuard, check_call

    build = await _build({"planner": servers})
    agent = build.specialists["planner"]
    assert set(tools) <= await _tool_names(agent)
    token = current_workspace.set(WorkspaceScope(session_id="s-1", state=DeepState(run_id="s-1")))
    try:
        assert not set(tools) & await _tool_names(agent)
        for policy in ("change", "diagnose"):
            for tool in tools:
                assert check_call(tool, {"view": "team"}, policy) is not None
        guards = [t for t in agent._user_toolsets if isinstance(t, ReadOnlyGuard)]
        for guard in guards:
            for tool in tools:
                with pytest.raises(ModelRetry):
                    await guard.call_tool(tool, {"view": "team"}, None, None)
    finally:
        current_workspace.reset(token)


# --- an upload folder in the entry -------------------------------------------

FOLDER = "Reports/RFP"
UPLOAD = {"destination": "GRAPH", "site": PINS["site"], "library": PINS["library"],
          "upload_folder": FOLDER, "allow_upload": True}
UPLOAD_APP = {k: v for k, v in APP_ONLY.items() if k not in ("path", "views")}
UPLOAD_APP.update(upload_folder=FOLDER)


def test_storage_pins_the_stored_block_of_an_entry_without_upload_keys():
    """An entry of today is stored exactly as before: same keys, same order,
    same text."""
    from agents.db import prepare_servers
    from agents.sharepoint_views import clean_views

    _, _, oauth_json = prepare_servers(
        [{"url": URL, "auth_mode": "destination", "oauth": copy.deepcopy(DEST)}], None)
    # The views in their checked form, key order included (`views_config`).
    expected = {"destination": "GRAPH", "site": PINS["site"], "library": PINS["library"],
                "path": PINS["path"], "views": clean_views(VIEWS)}
    assert oauth_json == json.dumps(expected)
    _, _, app_json = prepare_servers(
        [{"url": URL, "auth_mode": "app_only", "oauth": copy.deepcopy(APP_ONLY)}], None)
    assert list(json.loads(app_json)) == ["client_id", "client_secret", "token_url", "scope",
                                          "site", "library", "path", "views"]


def test_storage_keeps_an_upload_folder_and_its_switch_only_as_true():
    from agents.db import _clean_oauth

    stored = _clean_oauth({**UPLOAD, "user_context": False, "something": "else",
                           "allow_send": True}, "destination", None, url=URL)
    assert stored == UPLOAD and list(stored) == list(UPLOAD)
    off = _clean_oauth({**UPLOAD, "allow_upload": False}, "destination", None, url=URL)
    assert off == {k: v for k, v in UPLOAD.items() if k != "allow_upload"}
    both = _clean_oauth({**DEST, "upload_folder": FOLDER, "allow_upload": True},
                        "destination", None, url=URL)
    assert list(both) == ["destination", "site", "library", "path", "views",
                          "upload_folder", "allow_upload"]
    assert _clean_oauth(both, "destination", None, url=URL) == both
    app = _clean_oauth(UPLOAD_APP, "app_only", None, url=URL)
    assert app == UPLOAD_APP


@pytest.mark.parametrize("block, field", [
    ({**UPLOAD, "allow_upload": "true"}, "oauth.allow_upload:"),
    ({**UPLOAD, "allow_upload": 1}, "oauth.allow_upload:"),
    ({k: v for k, v in UPLOAD.items() if k != "upload_folder"}, "oauth.allow_upload:"),
    ({**UPLOAD, "upload_folder": "Reports/" + SECRET + ".xlsx"}, "oauth.upload_folder:"),
    ({**UPLOAD, "upload_folder": " " + FOLDER}, "oauth.upload_folder:"),
    ({**UPLOAD, "upload_folder": ""}, "oauth.upload_folder:"),
    ({**UPLOAD, "path": PINS["path"]}, "oauth.views:"),
    ({**UPLOAD, "views": VIEWS}, "oauth.path:"),
    ({**DEST, "views": None}, "oauth.views:"),
    ({k: v for k, v in UPLOAD.items() if k not in ("upload_folder", "allow_upload")},
     "oauth: needs a workbook"),
    ({**UPLOAD, "user_context": True}, "oauth.user_context:"),
])
def test_storage_refuses_an_entry_that_is_neither_by_field(block, field):
    from agents.db import _clean_oauth

    with pytest.raises(ValueError) as refused:
        _clean_oauth(block, "destination", None, url=URL)
    assert str(refused.value).startswith(field), str(refused.value)
    assert SECRET not in str(refused.value)


def test_admin_accepts_an_upload_folder_and_hands_it_on_as_typed():
    from agents.db import prepare_servers

    payload = _payload(**UPLOAD)
    seen = payload.oauth.to_config()
    assert seen == UPLOAD
    _, _, oauth_json = prepare_servers(
        [{"url": URL, "auth_mode": "destination", "oauth": seen}], None)
    assert json.loads(oauth_json) == UPLOAD
    both = _payload(**{**DEST, "upload_folder": FOLDER}).oauth.to_config()
    assert both == {**DEST, "upload_folder": FOLDER}
    # Switched off, or left out, the switch is not handed on.
    assert "allow_upload" not in _payload(**{**UPLOAD, "allow_upload": False}).oauth.to_config()
    assert "allow_upload" not in _payload(**{**UPLOAD, "allow_upload": None}).oauth.to_config()
    assert _payload("app_only", **UPLOAD_APP).oauth.to_config() == UPLOAD_APP


@pytest.mark.parametrize("block, message", [
    ({**UPLOAD, "allow_upload": "true"}, "allow_upload"),
    ({**UPLOAD, "allow_upload": 1}, "allow_upload"),
    ({k: v for k, v in UPLOAD.items() if k != "upload_folder"},
     "oauth.allow_upload: requires oauth.upload_folder"),
    ({**UPLOAD, "upload_folder": "Reports/" + SECRET + ".xlsx"}, "oauth.upload_folder"),
    ({**UPLOAD, "upload_folder": FOLDER + " "}, "oauth.upload_folder"),
    ({**UPLOAD, "upload_folder": 7}, "upload_folder"),
    ({**UPLOAD, "path": PINS["path"]}, "oauth.views"),
    ({**UPLOAD, "views": VIEWS}, "oauth.path"),
    ({k: v for k, v in UPLOAD.items() if k not in ("upload_folder", "allow_upload")},
     "oauth: needs a workbook (path and views) or an upload_folder"),
])
def test_admin_refuses_an_upload_entry_by_field(block, message):
    assert message in _refusal("destination", block)


def test_the_upload_keys_belong_to_this_entry_only():
    for key, value in (("upload_folder", FOLDER), ("allow_upload", True)):
        text = _refusal("destination", {"destination": "D", "team": "t", key: value},
                        url="builtin:teams")
        assert "belong to a builtin:sharepoint entry only" in text
    # Unset on another server, as a client that sends every field does.
    _payload(url="builtin:teams", destination="D", team="t", upload_folder=None,
             allow_upload=None)


def test_the_factory_builds_an_entry_without_a_workbook():
    from agents.builtins import build_builtin_toolset

    toolset = build_builtin_toolset(URL, {**UPLOAD_APP, "allow_upload": True}, "app_only")
    assert set(toolset.tools) == {"upload_workbook"}
    closed = build_builtin_toolset(URL, UPLOAD_APP, "app_only")
    assert set(closed.tools) == set()
    both = build_builtin_toolset(URL, {**APP_ONLY, "upload_folder": FOLDER}, "app_only")
    assert set(both.tools) == {"read_table", "read_calendar"}
    for bad, field in (({**UPLOAD_APP, "path": PINS["path"]}, "oauth.views"),
                       ({**UPLOAD_APP, "allow_upload": "true"}, "oauth.allow_upload")):
        with pytest.raises(ValueError, match=f"^{field}"):
            build_builtin_toolset(URL, bad, "app_only")


def test_an_agent_save_that_changes_the_upload_keys_is_a_change():
    from agents.admin import _entry_signature

    def sig(oauth: dict[str, Any]) -> Any:
        return _entry_signature([{"url": URL, "auth_mode": "destination", "oauth": oauth}])

    base = sig(DEST)
    assert sig(copy.deepcopy(DEST)) == base
    assert sig({**DEST, "upload_folder": FOLDER}) != base
    assert sig({**DEST, "upload_folder": FOLDER, "allow_upload": True}) \
        != sig({**DEST, "upload_folder": FOLDER})
    assert sig({**DEST, "upload_folder": "Other"}) != sig({**DEST, "upload_folder": FOLDER})
    # Switched off is the same as left out.
    assert sig({**DEST, "upload_folder": FOLDER, "allow_upload": False}) \
        == sig({**DEST, "upload_folder": FOLDER})
    # Not a data catalogue source: the graph is not rebuilt for it.
    from agents.admin import _catalogue_part
    assert _catalogue_part(sig({**DEST, "upload_folder": FOLDER, "allow_upload": True})) == []


# --- the register and the documents folder ------------------------------------

DOCS = "Reports/RFP/Supplier documents"
REGISTER = {
    "path": "Reports/RFP supplier register.xlsx",
    "sheet": "Suppliers",
    "key": ["Event id", "Supplier"],
    "columns": ["Event id", "Title", "Supplier", "Remarks"],
    "manual_columns": ["Comment"],
}
GENERAL = {**UPLOAD, "documents_folder": DOCS, "register": REGISTER}


def test_storage_keeps_the_register_and_documents_folder_in_their_checked_form():
    from agents.db import _clean_oauth, prepare_servers

    stored = _clean_oauth(copy.deepcopy(GENERAL), "destination", None, url=URL)
    assert stored == GENERAL
    assert list(stored) == ["destination", "site", "library", "upload_folder",
                            "allow_upload", "documents_folder", "register"]
    assert list(stored["register"]) == ["path", "sheet", "key", "columns", "manual_columns"]
    # Stored again, unchanged.
    assert _clean_oauth(copy.deepcopy(stored), "destination", None, url=URL) == stored
    # Plain JSON, the key order of the checked form, whatever order was posted.
    shuffled = {**UPLOAD, "register": dict(reversed(list(REGISTER.items())))}
    _, _, oauth_json = prepare_servers(
        [{"url": URL, "auth_mode": "destination", "oauth": shuffled}], None)
    assert json.loads(oauth_json)["register"] == REGISTER
    assert list(json.loads(oauth_json)["register"]) == list(REGISTER)
    # manual_columns absent or empty is not stored.
    bare = {k: v for k, v in REGISTER.items() if k != "manual_columns"}
    for manual in ({}, {"manual_columns": []}):
        out = _clean_oauth({**UPLOAD, "register": {**bare, **manual}}, "destination",
                           None, url=URL)
        assert out["register"] == bare
    # Each key alone, on app_only too.
    app = {**UPLOAD_APP, "allow_upload": True, "documents_folder": DOCS}
    assert _clean_oauth(app, "app_only", None, url=URL) == app


def test_storage_of_an_entry_without_the_new_keys_is_byte_for_byte_as_before():
    from agents.db import prepare_servers

    _, _, upload_json = prepare_servers(
        [{"url": URL, "auth_mode": "destination", "oauth": copy.deepcopy(UPLOAD)}], None)
    assert upload_json == json.dumps(UPLOAD)
    # A null key is "not set" and leaves no trace.
    _, _, null_json = prepare_servers(
        [{"url": URL, "auth_mode": "destination",
          "oauth": {**UPLOAD, "register": None, "documents_folder": None}}], None)
    assert null_json == json.dumps(UPLOAD)


@pytest.mark.parametrize("block, field", [
    ({**UPLOAD, "allow_upload": False, "register": REGISTER},
     "oauth.register: requires oauth.allow_upload"),
    ({**UPLOAD, "allow_upload": False, "documents_folder": DOCS},
     "oauth.documents_folder: requires oauth.allow_upload"),
    ({**GENERAL, "register": {**REGISTER, "extra": SECRET}}, "oauth.register: unknown key"),
    ({**GENERAL, "register": {**REGISTER, "key": [SECRET]}}, "oauth.register.key[0]:"),
    ({**GENERAL, "register": {**REGISTER, "columns": [SECRET + " "]}},
     "oauth.register.columns[0]:"),
    ({**GENERAL, "register": {**REGISTER, "sheet": SECRET + "/"}}, "oauth.register.sheet:"),
    ({**GENERAL, "documents_folder": " " + SECRET}, "oauth.documents_folder:"),
    ({**GENERAL, "register": [SECRET]}, "oauth.register: must be an object"),
])
def test_storage_refuses_a_bad_register_or_folder_by_field(block, field):
    from agents.db import _clean_oauth

    with pytest.raises(ValueError) as refused:
        _clean_oauth(block, "destination", None, url=URL)
    assert str(refused.value).startswith(field), str(refused.value)
    assert SECRET not in str(refused.value)


def test_admin_hands_the_register_and_folder_on_as_typed():
    from agents.db import prepare_servers

    seen = _payload(**copy.deepcopy(GENERAL)).oauth.to_config()
    assert seen == GENERAL
    _, _, oauth_json = prepare_servers(
        [{"url": URL, "auth_mode": "destination", "oauth": seen}], None)
    assert json.loads(oauth_json) == GENERAL
    # Unset: nothing is handed on.
    plain = _payload(**{**UPLOAD, "register": None, "documents_folder": None})
    assert plain.oauth.to_config() == UPLOAD
    # A stored block round-trips through the payload unchanged (edit, export,
    # bundle import).
    assert _payload(**json.loads(oauth_json)).oauth.to_config() == GENERAL


@pytest.mark.parametrize("block, message", [
    ({**UPLOAD, "allow_upload": False, "register": REGISTER},
     "oauth.register: requires oauth.allow_upload"),
    ({**UPLOAD, "allow_upload": None, "documents_folder": DOCS},
     "oauth.documents_folder: requires oauth.allow_upload"),
    ({**GENERAL, "register": {**REGISTER, "extra": SECRET}}, "oauth.register: unknown key"),
    ({**GENERAL, "register": {**REGISTER, "key": [SECRET]}}, "oauth.register.key[0]"),
    ({**GENERAL, "register": {}}, "oauth.register.path"),
    ({**GENERAL, "documents_folder": SECRET + " "}, "oauth.documents_folder"),
    ({**GENERAL, "documents_folder": 7}, "documents_folder"),
])
def test_admin_refuses_a_bad_register_or_folder_by_field(block, message):
    assert message in _refusal("destination", block)


def test_the_register_and_folder_belong_to_this_entry_only():
    for key, value in (("documents_folder", DOCS), ("register", REGISTER)):
        text = _refusal("destination", {"destination": "D", "team": "t", key: value},
                        url="builtin:teams")
        assert "belong to a builtin:sharepoint entry only" in text
    _payload(url="builtin:teams", destination="D", team="t", documents_folder=None,
             register=None)


def test_an_agent_save_that_changes_the_register_is_a_change():
    from agents.admin import _entry_signature

    def sig(oauth: dict[str, Any]) -> Any:
        return _entry_signature([{"url": URL, "auth_mode": "destination", "oauth": oauth}])

    base = sig(UPLOAD)
    assert sig({**UPLOAD, "documents_folder": DOCS}) != base
    assert sig({**UPLOAD, "register": REGISTER}) != base
    assert sig({**UPLOAD, "register": {**REGISTER, "sheet": "Other"}}) \
        != sig({**UPLOAD, "register": REGISTER})


def test_identifier_columns_pass_the_gate_storage_and_signature():
    from agents.admin import _entry_signature
    from agents.db import _clean_oauth

    ids = {**GENERAL, "register": {**REGISTER, "identifier_columns": ["Event id"]}}
    assert _payload(**copy.deepcopy(ids)).oauth.to_config() == ids
    stored = _clean_oauth(copy.deepcopy(ids), "destination", None, url=URL)
    assert stored == ids
    assert list(stored["register"])[-1] == "identifier_columns"
    for none in ([], None):
        out = _clean_oauth({**GENERAL, "register": {**REGISTER, "identifier_columns": none}},
                           "destination", None, url=URL)
        assert out == GENERAL
    with pytest.raises(ValueError) as refused:
        _clean_oauth({**GENERAL, "register": {**REGISTER, "identifier_columns": [SECRET]}},
                     "destination", None, url=URL)
    assert str(refused.value).startswith("oauth.register.identifier_columns[0]:")
    assert SECRET not in str(refused.value)

    def sig(oauth: dict[str, Any]) -> Any:
        return _entry_signature([{"url": URL, "auth_mode": "destination", "oauth": oauth}])

    assert sig(ids) != sig(GENERAL)


async def test_export_and_reimport_keep_the_register_and_folder(client):
    await _wipe()
    r = await client.post("/admin/api/import",
                          json={"agents": [_agent("sp-general", "destination", GENERAL)]})
    assert r.status_code == 200, r.text
    stored = {"sp-general": [{"url": URL, "auth_mode": "destination", "oauth": GENERAL}]}
    assert await _rows() == stored
    exported = await client.get("/admin/api/export")
    assert exported.status_code == 200
    (agent,) = [a for a in exported.json()["agents"] if a["name"] == "sp-general"]
    assert agent["mcp_servers"][0]["oauth"] == {**GENERAL, "has_client_secret": False}
    for replace in (False, True):
        r = await client.post("/admin/api/import",
                              json={"agents": [agent], "replace": replace})
        assert r.status_code == 200, r.text
        assert await _rows() == stored


@pytest.mark.parametrize("workbook", [REGISTER["path"], REGISTER["path"].upper()])
def test_gate_and_storage_refuse_a_register_that_is_the_workbook(workbook):
    from agents.db import _clean_oauth

    block = {**DEST, "path": workbook, "upload_folder": FOLDER, "allow_upload": True,
             "register": REGISTER}
    message = "oauth.register.path: must not be the workbook in oauth.path"
    with pytest.raises(ValueError) as refused:
        _clean_oauth(block, "destination", None, url=URL)
    assert str(refused.value) == message
    assert message in _refusal("destination", block)


def test_gate_and_storage_refuse_a_register_without_an_upload_folder():
    from agents.db import _clean_oauth

    block = {**DEST, "allow_upload": True, "register": REGISTER}
    message = "oauth.allow_upload: requires oauth.upload_folder"
    with pytest.raises(ValueError) as refused:
        _clean_oauth(block, "destination", None, url=URL)
    assert str(refused.value) == message
    assert message in _refusal("destination", block)
