"""Connector library, task 1: the one reading of a connector's fields and of
each type's configuration (``agents/connectors/config.py``) and the type
registry (``agents/connectors/types.py``).

Every refusal is a fixed ``<field>: <rule>`` text that never repeats what was
sent: each refusal test sends a value with the marker ``LEAK`` in it and
asserts the marker is not in the message.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_config.py -q
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()

from agents.connectors import config as cc  # noqa: E402
from agents.connectors import types as ct  # noqa: E402

LEAK = "LEAKzz"
TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "11111111-2222-3333-4444-555555555555"


def refusal(fn: Any, *args: Any) -> str:
    with pytest.raises(cc.ConnectorConfigError) as info:
        fn(*args)
    message = str(info.value)
    assert LEAK not in message, message
    return message


# ---------------------------------------------------------------------------
# The entry's own fields
# ---------------------------------------------------------------------------
def test_slug() -> None:
    assert cc.check_slug("work_mail") == "work_mail"
    assert cc.check_slug("a" * 24) == "a" * 24
    expected = ("slug: must start with a lower-case letter and hold at most 24 "
                "lower-case letters, digits and underscores")
    for bad in ("", "Work", "1mail", "a" * 25, "work-mail", f"{LEAK}", " mail", 7, None):
        assert refusal(cc.check_slug, bad) == expected


def test_type_audience_enabled() -> None:
    assert cc.check_type("gmail") == "gmail"
    assert refusal(cc.check_type, LEAK) == (
        "type: must be one of mcp, outlook_mail, outlook_calendar, gmail, agent_tools, teams, "
        "sharepoint")
    assert cc.check_audience("advanced") == "advanced"
    assert refusal(cc.check_audience, LEAK) == "audience: must be everyone or advanced"
    assert cc.check_enabled(False) is False
    for bad in ("true", 1, None):
        assert refusal(cc.check_enabled, bad) == "enabled: must be true or false"


def test_name() -> None:
    assert cc.check_name("Work mail") == "Work mail"
    assert refusal(cc.check_name, 5) == "name: must be text"
    assert refusal(cc.check_name, "   ") == "name: must not be empty"
    assert refusal(cc.check_name, f" {LEAK}") == "name: must not begin or end with whitespace"
    assert refusal(cc.check_name, f"{LEAK}\nx") == (
        "name: must be one line without control or format characters")
    assert refusal(cc.check_name, f"{LEAK}\u202ex") == (
        "name: must be one line without control or format characters")
    # Counted in UTF-16 units, as HANA counts NVARCHAR(120).
    assert cc.check_name("x" * 120) == "x" * 120
    assert refusal(cc.check_name, LEAK + "\U0001F600" * 58) == (
        "name: must be at most 120 characters")


def test_description() -> None:
    assert cc.check_description("") == ""
    assert cc.check_description("Line one\nline two\tend") == "Line one\nline two\tend"
    assert refusal(cc.check_description, None) == "description: must be text"
    assert refusal(cc.check_description, f"{LEAK} ") == (
        "description: must not begin or end with whitespace")
    assert refusal(cc.check_description, f"{LEAK}\rx") == (
        "description: must not hold control or format characters other than "
        "line feeds and tabs")
    assert refusal(cc.check_description, LEAK + "y" * 500) == (
        "description: must be at most 500 characters")


# ---------------------------------------------------------------------------
# outlook_mail / outlook_calendar / gmail
# ---------------------------------------------------------------------------
def test_outlook_mail_clean_and_defaults() -> None:
    cleaned = cc.check_config("outlook_mail", {"tenant": TENANT, "client_id": CLIENT})
    assert cleaned == {"tenant": TENANT, "client_id": CLIENT, "allow_send": False}
    full = cc.check_config("outlook_mail", {
        "tenant": "contoso.example", "client_id": CLIENT, "allow_send": True,
        "recipient_domains": ["example.com", "contoso.example"]})
    assert full == {"tenant": "contoso.example", "client_id": CLIENT, "allow_send": True,
                    "recipient_domains": ["example.com", "contoso.example"]}
    # An empty list is the same as none.
    assert "recipient_domains" not in cc.check_config(
        "outlook_mail", {"tenant": TENANT, "client_id": CLIENT, "recipient_domains": []})


def test_outlook_tenant_rules() -> None:
    rule = ("config.tenant: must be a tenant id (GUID) or a verified domain; common, "
            "consumers and organizations are refused")
    for bad in ("common", "consumers", "organizations", "Contoso.example", f"{LEAK}.example",
                "x" * 65, "", ".example", "example.", "a..b", 7, None,
                # The consumers tenant by its id, in either case.
                "9188040d-6c67-4c5b-b112-36a304b66dad", "9188040D-6C67-4C5B-B112-36A304B66DAD"):
        cfg = {"tenant": bad, "client_id": CLIENT}
        assert refusal(cc.check_config, "outlook_mail", cfg) == rule
    assert refusal(cc.check_config, "outlook_mail", {"client_id": CLIENT}) == rule


def test_outlook_client_id_and_switches() -> None:
    assert refusal(cc.check_config, "outlook_mail", {"tenant": TENANT, "client_id": LEAK}) == (
        "config.client_id: must be the application (client) id, a GUID")
    assert refusal(cc.check_config, "outlook_mail",
                   {"tenant": TENANT, "client_id": CLIENT, "allow_send": "true"}) == (
        "config.allow_send: must be true or false")
    assert refusal(cc.check_config, "outlook_mail",
                   {"tenant": TENANT, "client_id": CLIENT, "allow_write": True}) == (
        "config: holds a key this type does not know")
    assert refusal(cc.check_config, "outlook_mail",
                   {"tenant": TENANT, "client_id": CLIENT, LEAK: 1}) == (
        "config: holds a key this type does not know")
    assert refusal(cc.check_config, "outlook_mail", [LEAK]) == "config: must be an object"


def test_domain_lists() -> None:
    base = {"tenant": TENANT, "client_id": CLIENT}
    assert refusal(cc.check_config, "outlook_mail",
                   {**base, "recipient_domains": f"{LEAK}.com"}) == (
        "config.recipient_domains: must be a list of domains")
    assert refusal(cc.check_config, "outlook_mail",
                   {**base, "recipient_domains": ["example.com", f"{LEAK}.com"]}) == (
        "config.recipient_domains[1]: must be a lower-case domain name")
    assert refusal(cc.check_config, "outlook_mail",
                   {**base, "recipient_domains": ["example.com", "example.com"]}) == (
        "config.recipient_domains[1]: listed twice")
    many = [f"d{i}.example" for i in range(21)]
    assert refusal(cc.check_config, "outlook_mail", {**base, "recipient_domains": many}) == (
        "config.recipient_domains: at most 20 domains")
    for bad in ("localhost", "-a.example", "a_b.example", "example.com.", 5):
        with pytest.raises(cc.ConnectorConfigError):
            cc.check_config("outlook_mail", {**base, "recipient_domains": [bad]})


def test_outlook_calendar() -> None:
    cleaned = cc.check_config("outlook_calendar", {"tenant": TENANT, "client_id": CLIENT})
    assert cleaned == {"tenant": TENANT, "client_id": CLIENT, "allow_write": False,
                       "max_window_days": 31}
    cleaned = cc.check_config("outlook_calendar", {
        "tenant": TENANT, "client_id": CLIENT, "allow_write": True,
        "attendee_domains": ["example.com"], "max_window_days": 62})
    assert cleaned["attendee_domains"] == ["example.com"] and cleaned["max_window_days"] == 62
    for bad in (0, 63, True, "31", 3.0):
        assert refusal(cc.check_config, "outlook_calendar",
                       {"tenant": TENANT, "client_id": CLIENT, "max_window_days": bad}) == (
            "config.max_window_days: must be a whole number from 1 to 62")
    assert refusal(cc.check_config, "outlook_calendar",
                   {"tenant": TENANT, "client_id": CLIENT, "allow_send": True}) == (
        "config: holds a key this type does not know")


def test_gmail() -> None:
    cid = "123-abc.apps.googleusercontent.com"
    assert cc.check_config("gmail", {"client_id": cid}) == {"client_id": cid, "allow_send": False}
    assert refusal(cc.check_config, "gmail", {"client_id": f"{LEAK} x"}) == (
        "config.client_id: must be 1 to 200 letters, digits, dots, hyphens and underscores")
    assert refusal(cc.check_config, "gmail", {"client_id": cid, "tenant": TENANT}) == (
        "config: holds a key this type does not know")


# ---------------------------------------------------------------------------
# agent_tools
# ---------------------------------------------------------------------------
def test_agent_tools_config() -> None:
    assert cc.check_config("agent_tools", {"agent": "notes helper"}) == {"agent": "notes helper"}
    assert refusal(cc.check_config, "agent_tools", {"agent": f"{LEAK}!"}) == (
        "config.agent: must be the name of an admin agent")
    assert refusal(cc.check_config, "agent_tools", {}) == (
        "config.agent: must be the name of an admin agent")


@pytest.mark.parametrize("servers, rule", [
    ([{"url": "builtin:hana", "auth_mode": "destination"}], "a builtin:hana entry"),
    ([{"url": "Builtin:Hana/", "auth_mode": "destination"}], "a builtin:hana entry"),
    ([{"url": "builtin:bitbucket", "auth_mode": "destination",
       "oauth": {"allow_approve": True}}], "a builtin:bitbucket entry that approves"),
    ([{"url": "builtin:bitbucket", "auth_mode": "destination",
       "oauth": {"allow_approve": "true"}}], "a builtin:bitbucket entry that approves"),
    ([{"url": "builtin:ariba", "auth_mode": "destination"}], "a builtin:ariba entry"),
    ([{"url": "builtin:odata", "auth_mode": "destination",
       "oauth": {"services": ["s"], "allow_write": True}}],
     "a builtin:odata entry with allow_write"),
    ([{"url": "builtin:reconcile", "auth_mode": "none"}], "a builtin:reconcile entry"),
    ([{"url": "builtin:outlook", "auth_mode": "oauth2", "oauth": {"allow_send": True}}],
     "a builtin:outlook entry with allow_send"),
    ([{"url": "builtin:gmail", "auth_mode": "oauth2", "oauth": {"allow_send": 1}}],
     "a builtin:gmail entry with allow_send"),
    ([{"url": "builtin:teams", "auth_mode": "oauth2", "oauth": {"allow_send": True}}],
     "a builtin:teams entry with allow_send"),
    ([{"url": "builtin:slack", "auth_mode": "destination", "oauth": {"allow_send": True}}],
     "a builtin:slack entry with allow_send"),
    ([{"url": "builtin:smtp", "auth_mode": "destination", "oauth": {"allow_send": True}}],
     "a builtin:smtp entry with allow_send"),
    # Every other write switch: nothing leaves without a confirmation card.
    ([{"url": "builtin:git", "auth_mode": "destination", "oauth": {"allow_push": True}}],
     "a builtin:git entry with allow_push"),
    ([{"url": "builtin:git", "auth_mode": "destination",
       "oauth": {"allow_pull_request": True}}], "a builtin:git entry with allow_pull_request"),
    ([{"url": "builtin:jira", "auth_mode": "destination", "oauth": {"allow_comment": True}}],
     "a builtin:jira entry with allow_comment"),
    ([{"url": "builtin:bitbucket", "auth_mode": "destination",
       "oauth": {"allow_comment": True, "allow_approve": False}}],
     "a builtin:bitbucket entry with allow_comment"),
    ([{"url": "builtin:sharepoint", "auth_mode": "destination",
       "oauth": {"allow_upload": "true"}}], "a builtin:sharepoint entry with allow_upload"),
    ([{"url": "Builtin:Git/", "auth_mode": "destination", "oauth": {"allow_push": 1}}],
     "a builtin:git entry with allow_push"),
])
def test_agent_tools_problem_refuses_never_connectors(servers: list, rule: str) -> None:
    ok = {"url": "builtin:sapnotes", "auth_mode": "none"}
    assert cc.agent_tools_problem([ok, *servers]) == (
        f"an agent offered as a connector may not hold {rule}")


def test_agent_tools_problem_allows_the_rest() -> None:
    assert cc.agent_tools_problem([
        {"url": "builtin:sapnotes", "auth_mode": "none"},
        {"url": "builtin:bitbucket", "auth_mode": "destination",
         "oauth": {"allow_comment": False, "allow_approve": False}},
        {"url": "builtin:odata", "auth_mode": "destination", "oauth": {"services": ["s"]}},
        {"url": "builtin:outlook", "auth_mode": "oauth2", "oauth": {"allow_send": False}},
        {"url": "builtin:git", "auth_mode": "destination", "oauth": {"repositories": ["a/b"]}},
        {"url": "builtin:jira", "auth_mode": "destination", "oauth": {"allow_comment": False}},
        {"url": "builtin:sharepoint", "auth_mode": "destination",
         "oauth": {"upload_folder": "Reports"}},
        {"url": "https://mcp.example.com/mcp", "auth_mode": "jwt"},
    ]) is None
    assert cc.agent_tools_problem([]) is None
    assert cc.agent_tools_problem(None) is None


def test_builtin_url_spellings_match_their_modules() -> None:
    """config.py names the built-ins as plain strings (it imports none of the
    toolsets); they must be the modules' own constants."""
    from agents.ariba_tools import BUILTIN_ARIBA_URL
    from agents.bitbucket_config import BUILTIN_BITBUCKET_URL
    from agents.git_config import BUILTIN_GIT_URL
    from agents.gmail_tools import BUILTIN_GMAIL_URL
    from agents.hana import BUILTIN_HANA_URL
    from agents.jira_tools import BUILTIN_JIRA_URL
    from agents.odata import BUILTIN_ODATA_URL
    from agents.outlook_tools import BUILTIN_OUTLOOK_URL
    from agents.reconcile import BUILTIN_RECONCILE_URL
    from agents.sharepoint_tools import BUILTIN_SHAREPOINT_URL
    from agents.slack_tools import BUILTIN_SLACK_URL
    from agents.smtp_tools import BUILTIN_SMTP_URL
    from agents.teams_tools import BUILTIN_TEAMS_URL

    assert cc.NEVER_URLS == {BUILTIN_HANA_URL, BUILTIN_ARIBA_URL, BUILTIN_RECONCILE_URL}
    assert cc.APPROVING_URL == BUILTIN_BITBUCKET_URL
    assert cc.WRITING_URL == BUILTIN_ODATA_URL
    assert cc.SENDING_URLS == {BUILTIN_OUTLOOK_URL, BUILTIN_GMAIL_URL, BUILTIN_TEAMS_URL,
                               BUILTIN_SLACK_URL, BUILTIN_SMTP_URL}
    assert set(cc.WRITE_SWITCHES) == {BUILTIN_GIT_URL, BUILTIN_JIRA_URL,
                                      BUILTIN_BITBUCKET_URL, BUILTIN_SHAREPOINT_URL}


# ---------------------------------------------------------------------------
# mcp
# ---------------------------------------------------------------------------
@pytest.fixture
def allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_URL_ALLOWLIST", ".example.com")


def test_mcp_jwt_and_tool_lists(allowlist: None) -> None:
    cleaned = cc.check_config("mcp", {
        "url": "https://mcp.example.com/mcp/", "auth_mode": "jwt",
        "direct_tools": ["SAPRead", "SAPSearch"], "hidden_tools": ["SAPWrite"]})
    assert cleaned == {"url": "https://mcp.example.com/mcp", "auth_mode": "jwt",
                       "direct_tools": ["SAPRead", "SAPSearch"], "hidden_tools": ["SAPWrite"]}
    assert cc.check_config("mcp", {"url": "https://mcp.example.com/mcp", "auth_mode": "jwt",
                                   "direct_tools": []}) == {
        "url": "https://mcp.example.com/mcp", "auth_mode": "jwt"}


def test_mcp_tool_name_rules(allowlist: None) -> None:
    base = {"url": "https://mcp.example.com/mcp", "auth_mode": "jwt"}
    assert refusal(cc.check_config, "mcp", {**base, "direct_tools": ["ok", f"{LEAK} x"]}) == (
        "config.direct_tools[1]: must be a tool name of 1 to 64 letters, digits, _ . -")
    assert refusal(cc.check_config, "mcp", {**base, "hidden_tools": ["a", "a"]}) == (
        "config.hidden_tools[1]: listed twice")
    assert refusal(cc.check_config, "mcp", {**base, "direct_tools": ["a"],
                                            "hidden_tools": ["a"]}) == (
        "config.hidden_tools[0]: also listed in direct_tools")
    assert refusal(cc.check_config, "mcp", {**base, "direct_tools": [f"t{i}" for i in range(101)]}
                   ) == "config.direct_tools: at most 100 tool names"
    assert refusal(cc.check_config, "mcp", {**base, "direct_tools": LEAK}) == (
        "config.direct_tools: must be a list of tool names")


def test_mcp_url_rules_are_the_agent_gate(allowlist: None) -> None:
    assert refusal(cc.check_config, "mcp", {"url": "builtin:sapnotes", "auth_mode": "jwt"}) == (
        "config.url: a builtin: toolset cannot be a connector")
    assert refusal(cc.check_config, "mcp", {"url": f"http://{LEAK}.example.com/mcp",
                                            "auth_mode": "jwt"}) == (
        "config: url must use https:// (set auth_mode=none for public servers)")
    assert refusal(cc.check_config, "mcp", {"url": f"https://u@{LEAK}.example.com/mcp",
                                            "auth_mode": "jwt"}) == (
        "config: url must not carry credentials (user@host)")
    # MCP_URL_ALLOWLIST applies, as for an admin agent's jwt server.
    message = refusal(cc.check_config, "mcp", {"url": f"https://{LEAK}.other.test/mcp",
                                               "auth_mode": "jwt"})
    assert message.startswith("config: url is not in MCP_URL_ALLOWLIST")
    assert refusal(cc.check_config, "mcp", {"auth_mode": "jwt"}) == "config.url: required"


def test_mcp_without_allowlist_needs_a_btp_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_URL_ALLOWLIST", raising=False)
    assert refusal(cc.check_config, "mcp", {"url": f"https://{LEAK}.example.com/mcp",
                                            "auth_mode": "jwt"}).startswith(
        "config: url must be a BTP-hosted URL")
    cleaned = cc.check_config("mcp", {"url": "https://arc1.cfapps.example.hana.ondemand.com/mcp",
                                      "auth_mode": "jwt"})
    assert cleaned["auth_mode"] == "jwt"


def test_mcp_modes(allowlist: None) -> None:
    url = "https://mcp.example.com/mcp"
    assert refusal(cc.check_config, "mcp", {"url": url, "auth_mode": LEAK}) == (
        "config.auth_mode: must be jwt, oauth2 or destination")
    assert cc.check_config("mcp", {"url": url, "auth_mode": "oauth2", "oauth": {"dcr": True}}) == {
        "url": url, "auth_mode": "oauth2", "oauth": {"dcr": True}}
    manual = {"authorize_url": "https://login.example.com/authorize",
              "token_url": "https://login.example.com/token", "client_id": "app",
              "scope": "read write"}
    assert cc.check_config("mcp", {"url": url, "auth_mode": "oauth2", "oauth": manual}) == {
        "url": url, "auth_mode": "oauth2", "oauth": manual}
    oauth_rule = ('config.oauth: must be {"dcr": true}, or authorize_url, token_url and '
                  "client_id with an optional scope")
    for bad in (None, {}, {"dcr": False}, {"dcr": True, "client_id": "x"},
                {"authorize_url": "https://login.example.com/a", "client_id": "x"},
                {**manual, LEAK: 1}, {**manual, "client_secret": LEAK}):
        assert refusal(cc.check_config, "mcp",
                       {"url": url, "auth_mode": "oauth2", "oauth": bad}) == oauth_rule
    assert refusal(cc.check_config, "mcp", {"url": url, "auth_mode": "oauth2", "oauth": {
        **manual, "token_url": f"https://u@{LEAK}.example.com/t"}}) == (
        "config: oauth.token_url must not carry credentials (user@host)")
    assert refusal(cc.check_config, "mcp", {"url": url, "auth_mode": "jwt",
                                            "oauth": {"dcr": True}}) == (
        "config.oauth: only with auth_mode oauth2")
    # destination: the destination names the host; no allow-list there.
    dest = cc.check_config("mcp", {"url": "https://any.other.test/mcp",
                                   "auth_mode": "destination", "destination": "ARC1_DEV",
                                   "user_context": True})
    assert dest == {"url": "https://any.other.test/mcp", "auth_mode": "destination",
                    "destination": "ARC1_DEV", "user_context": True}
    off = cc.check_config("mcp", {"url": url, "auth_mode": "destination",
                                  "destination": "D", "user_context": False})
    assert "user_context" not in off
    assert refusal(cc.check_config, "mcp", {"url": url, "auth_mode": "destination"}) == (
        "config.destination: must be a destination name of 1 to 200 letters, digits, _ . -")
    assert refusal(cc.check_config, "mcp", {"url": url, "auth_mode": "destination",
                                            "destination": "D", "user_context": "yes"}) == (
        "config.user_context: must be true or false")
    assert refusal(cc.check_config, "mcp", {"url": url, "auth_mode": "jwt",
                                            "destination": "D"}) == (
        "config.destination: only with auth_mode destination")


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------
def test_needs_secret() -> None:
    assert cc.needs_secret("outlook_mail", {}) and cc.needs_secret("gmail", {})
    assert cc.needs_secret("outlook_calendar", {})
    assert cc.needs_secret("mcp", {"auth_mode": "oauth2", "oauth": {"client_id": "x"}})
    assert not cc.needs_secret("mcp", {"auth_mode": "oauth2", "oauth": {"dcr": True}})
    assert not cc.needs_secret("mcp", {"auth_mode": "jwt"})
    assert not cc.needs_secret("agent_tools", {"agent": "a"})
    assert cc.needs_secret("teams", {}) and cc.needs_secret("sharepoint", {})


def test_check_secret() -> None:
    cfg = {"tenant": TENANT, "client_id": CLIENT}
    assert cc.check_secret("outlook_mail", cfg, {"client_secret": "abc~DEF.123"}) == {
        "client_secret": "abc~DEF.123"}
    shape = "secret: must be an object with client_secret and nothing else"
    for bad in ("x", {}, {"client_secret": "a", LEAK: 1}, {"secret": LEAK}):
        assert refusal(cc.check_secret, "outlook_mail", cfg, bad) == shape
    value = ("secret.client_secret: must be 1 to 2,048 characters without "
             "control characters or blanks")
    for bad in ("", f"{LEAK} x", f"{LEAK}\n", "y" * 2049, 5):
        assert refusal(cc.check_secret, "outlook_mail", cfg, {"client_secret": bad}) == value
    assert refusal(cc.check_secret, "agent_tools", {"agent": "a"},
                   {"client_secret": LEAK}) == "secret: this connector takes no secret"
    assert cc.check_secret("agent_tools", {"agent": "a"}, None) is None


# ---------------------------------------------------------------------------
# The type registry
# ---------------------------------------------------------------------------
def test_registered_types() -> None:
    assert tuple(ct.TYPES) == ("mcp", "outlook_mail", "outlook_calendar", "gmail", "agent_tools",
                               "teams", "sharepoint")
    assert tuple(ct.TYPES) == cc.CONNECTOR_TYPES
    for name, kind in ct.TYPES.items():
        assert kind.name == name
        assert isinstance(kind, ct.ConnectorType)
        described = kind.describe()
        assert described["type"] == name and described["label"]
        assert all(set(f) == {"key", "kind", "required", "secret"} for f in described["fields"])
    with pytest.raises(cc.ConnectorConfigError):
        ct.get_type("slack")


def test_scopes() -> None:
    mail = ct.get_type("outlook_mail")
    base = ("offline_access", "openid", "profile", "User.Read", "Mail.ReadWrite")
    assert mail.scopes({"allow_send": False}) == base
    assert mail.scopes({"allow_send": True}) == (*base, "Mail.Send")
    calendar = ct.get_type("outlook_calendar")
    assert calendar.scopes({}) == (
        "offline_access", "openid", "profile", "User.Read", "Calendars.Read",
        "Calendars.Read.Shared")
    assert calendar.scopes({"allow_write": True}) == (
        "offline_access", "openid", "profile", "User.Read", "Calendars.ReadWrite",
        "Calendars.Read.Shared")
    assert ct.get_type("gmail").scopes({}) == (
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose")
    mcp = ct.get_type("mcp")
    assert mcp.scopes({"auth_mode": "oauth2", "oauth": {"client_id": "x", "scope": "a  b"}}) == (
        "a", "b")
    assert mcp.scopes({"auth_mode": "oauth2", "oauth": {"dcr": True}}) == ()
    assert mcp.scopes({"auth_mode": "jwt"}) == ()


def test_sign_in_keys() -> None:
    mail, cal = ct.get_type("outlook_mail"), ct.get_type("outlook_calendar")
    digest = hashlib.sha256(f"{TENANT}|{CLIENT}".encode()).hexdigest()[:16]
    key = f"connector:microsoft:{digest}"
    assert mail.sign_in_key({"tenant": TENANT, "client_id": CLIENT}) == key
    # Mail and calendar on one app registration share one sign-in; the GUID's
    # case does not make a second one.
    assert cal.sign_in_key({"tenant": TENANT, "client_id": CLIENT.upper()}) == key
    assert mail.sign_in_key({"tenant": TENANT, "client_id": CLIENT[:-1] + "6"}) != key
    gmail_key = ct.get_type("gmail").sign_in_key({"client_id": "cid"})
    assert gmail_key == "connector:google:" + hashlib.sha256(b"cid").hexdigest()[:16]
    mcp = ct.get_type("mcp")
    assert mcp.sign_in_key({"url": "https://mcp.example.com/mcp", "auth_mode": "jwt"}) is None
    from agents.oauth2 import normalize_mcp_url

    url = "https://mcp.example.com/mcp"
    assert mcp.sign_in_key({"url": url, "auth_mode": "oauth2", "oauth": {"dcr": True}}) == (
        normalize_mcp_url(url))
    assert ct.get_type("agent_tools").sign_in_key({"agent": "a"}) is None


def test_kinds_and_actions() -> None:
    mcp = ct.get_type("mcp")
    assert mcp.kind({"auth_mode": "jwt"}) == "single_sign_on"
    assert mcp.kind({"auth_mode": "oauth2"}) == "personal"
    assert mcp.kind({"auth_mode": "destination", "destination": "D"}) == "shared"
    assert mcp.kind({"auth_mode": "destination", "destination": "D",
                     "user_context": True}) == "single_sign_on"
    for name in ("outlook_mail", "outlook_calendar", "gmail"):
        assert ct.get_type(name).kind({}) == "personal"
    assert ct.get_type("agent_tools").kind({"agent": "a"}) == "agent_tools"
    assert set(ct.KINDS) == {"personal", "single_sign_on", "shared", "agent_tools"}
    mail = ct.get_type("outlook_mail")
    assert mail.actions({"allow_send": False}) == ()
    assert mail.actions({"allow_send": True}) == ("mail_send", "mail_send_reply",
                                                  "mail_send_draft")
    assert ct.get_type("gmail").actions({"allow_send": True}) == mail.actions({"allow_send": True})
    cal = ct.get_type("outlook_calendar")
    assert cal.actions({"allow_write": True}) == (
        "calendar_create_event", "calendar_update_event", "calendar_cancel_event")
    assert cal.actions({}) == ()
    assert mcp.actions({"auth_mode": "jwt"}) == ("run_tool",)
    assert ct.get_type("agent_tools").actions({"agent": "a"}) == ()


def test_later_tasks_fill_the_toolset_card_and_executor() -> None:
    import asyncio

    # agent_tools: the turn lends the agent's own servers; the type has none.
    kind = ct.get_type("agent_tools")
    with pytest.raises(NotImplementedError):
        kind.build_toolset(None)
    with pytest.raises(NotImplementedError):
        kind.card("mail_send", {})
    with pytest.raises(NotImplementedError):
        asyncio.run(kind.execute("mail_send", {}, None))


# ---------------------------------------------------------------------------
# teams and sharepoint (2.67.0)
# ---------------------------------------------------------------------------
TEAM = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
TEAM2 = "12345678-9abc-def0-1234-56789abcdef0"
MS_BASE = ("offline_access", "openid", "profile", "User.Read")
BOTH = {"tenant": TENANT, "client_id": CLIENT}


def test_teams_clean_and_defaults() -> None:
    # allow_channel_read is written out, absent -> true; the others default false.
    assert cc.check_config("teams", dict(BOTH)) == {
        **BOTH, "allow_channel_read": True, "allow_channel_post": False,
        "allow_chats": False, "allow_chat_send": False}
    full = cc.check_config("teams", {
        **BOTH, "allow_channel_read": False, "allow_channel_post": True, "allow_chats": True,
        "allow_chat_send": True, "teams": [TEAM, TEAM2]})
    assert full == {**BOTH, "allow_channel_read": False, "allow_channel_post": True,
                    "allow_chats": True, "allow_chat_send": True, "teams": [TEAM, TEAM2]}
    # An empty or absent pin list is stored without the key.
    for empty in ([], None):
        assert "teams" not in cc.check_config("teams", {**BOTH, "teams": empty})
    # tenant and client id are outlook_mail's rules.
    assert refusal(cc.check_config, "teams", {**BOTH, "tenant": "common"}).startswith(
        "config.tenant: ")
    assert refusal(cc.check_config, "teams", {**BOTH, "client_id": LEAK}) == (
        "config.client_id: must be the application (client) id, a GUID")
    assert refusal(cc.check_config, "teams", {**BOTH, LEAK: 1}) == (
        "config: holds a key this type does not know")
    assert refusal(cc.check_config, "teams", {**BOTH, "allow_send": True}) == (
        "config: holds a key this type does not know")


def test_teams_switches_and_pins() -> None:
    for key in ("allow_channel_read", "allow_channel_post", "allow_chats", "allow_chat_send"):
        assert refusal(cc.check_config, "teams", {**BOTH, key: LEAK}) == (
            f"config.{key}: must be true or false")
        assert refusal(cc.check_config, "teams", {**BOTH, key: 1}) == (
            f"config.{key}: must be true or false")
    for chats in (False, None):
        cfg = {**BOTH, "allow_chat_send": True}
        if chats is not None:
            cfg["allow_chats"] = chats
        assert refusal(cc.check_config, "teams", cfg) == (
            "config.allow_chat_send: requires config.allow_chats")
    rule = "config.teams[1]: must be a team id (a lower-case GUID)"
    for bad in (TEAM2.upper(), f"{LEAK}", "19:abc@thread.tacv2", TEAM + " ", 7, None, ""):
        assert refusal(cc.check_config, "teams", {**BOTH, "teams": [TEAM, bad]}) == rule
    assert refusal(cc.check_config, "teams", {**BOTH, "teams": [TEAM, TEAM]}) == (
        "config.teams[1]: listed twice")
    assert refusal(cc.check_config, "teams", {**BOTH, "teams": LEAK}) == (
        "config.teams: must be a list of team ids")
    many = [f"{i:08x}-0000-0000-0000-000000000000" for i in range(51)]
    assert cc.check_config("teams", {**BOTH, "teams": many[:50]})["teams"] == many[:50]
    assert refusal(cc.check_config, "teams", {**BOTH, "teams": many}) == (
        "config.teams: at most 50 teams")


SITE = "https://contoso.sharepoint.com/sites/Finance"


def test_sharepoint_clean_and_defaults() -> None:
    assert cc.check_config("sharepoint", dict(BOTH)) == {**BOTH, "allow_upload": False}
    sites = [SITE, "https://contoso.sharepoint.com", "https://contoso.sharepoint.com/teams/a.b_c-1"]
    assert cc.check_config("sharepoint", {**BOTH, "allow_upload": True, "sites": sites}) == {
        **BOTH, "allow_upload": True, "sites": sites}
    for empty in ([], None):
        assert "sites" not in cc.check_config("sharepoint", {**BOTH, "sites": empty})
    assert refusal(cc.check_config, "sharepoint", {**BOTH, "allow_upload": "yes"}) == (
        "config.allow_upload: must be true or false")
    assert refusal(cc.check_config, "sharepoint", {**BOTH, "teams": []}) == (
        "config: holds a key this type does not know")
    assert refusal(cc.check_config, "sharepoint", {**BOTH, "tenant": None}).startswith(
        "config.tenant: ")


def test_sharepoint_site_rule_is_the_contracts() -> None:
    from agents.connectors import files_contract as fc

    rule = ("config.sites[1]: must be a SharePoint site URL "
            "(https://<tenant>.sharepoint.com/sites/<name>)")
    for bad in (
            f"https://{LEAK.lower()}.sharepoint.com/sites/{LEAK}/",  # trailing slash
            "https://Contoso.sharepoint.com/sites/a",                  # upper-case host
            "https://contoso-my.sharepoint.com",                       # OneDrive host
            "https://contoso-my.sharepoint.com/sites/a",
            "http://contoso.sharepoint.com/sites/a",
            "https://contoso.sharepoint.com:443/sites/a",
            "https://user@contoso.sharepoint.com/sites/a",
            "https://contoso.sharepoint.com/sites/a?x=1",
            "https://contoso.sharepoint.com/sites/a#f",
            "https://contoso.sharepoint.com/sites/..",
            "https://contoso.sharepoint.com/sites/.",
            "https://contoso.sharepoint.com/drives/a",
            "https://contoso.sharepoint.com/sites/a/b",
            "https://contoso.example.com/sites/a",
            "https://contoso.sharepoint.com/sites/" + "a" * 129,
            "", 5, None):
        assert not fc.is_site_url(bad), bad
        assert refusal(cc.check_config, "sharepoint", {**BOTH, "sites": [SITE, bad]}) == rule
    # Distinct case-insensitively.
    assert refusal(cc.check_config, "sharepoint",
                   {**BOTH, "sites": [SITE, SITE.replace("Finance", "FINANCE")]}) == (
        "config.sites[1]: listed twice")
    assert refusal(cc.check_config, "sharepoint", {**BOTH, "sites": SITE}) == (
        "config.sites: must be a list of site URLs")
    many = [f"https://contoso.sharepoint.com/sites/s{i}" for i in range(21)]
    assert cc.check_config("sharepoint", {**BOTH, "sites": many[:20]})["sites"] == many[:20]
    assert refusal(cc.check_config, "sharepoint", {**BOTH, "sites": many}) == (
        "config.sites: at most 20 sites")


def test_teams_and_sharepoint_secrets() -> None:
    for name in ("teams", "sharepoint"):
        assert cc.check_secret(name, BOTH, {"client_secret": "abc"}) == {"client_secret": "abc"}
        assert cc.check_secret(name, BOTH, None) is None


def test_teams_scopes_follow_the_switches() -> None:
    teams = ct.get_type("teams")
    base = (*MS_BASE, "Team.ReadBasic.All", "Channel.ReadBasic.All")
    off = {"allow_channel_read": False}
    assert teams.scopes(off) == base
    assert teams.scopes({"allow_channel_read": True}) == (*base, "ChannelMessage.Read.All")
    # A stored config without the key reads as channel reads on.
    assert teams.scopes({}) == (*base, "ChannelMessage.Read.All")
    assert teams.scopes({**off, "allow_channel_post": True}) == (*base, "ChannelMessage.Send")
    assert teams.scopes({**off, "allow_chats": True}) == (*base, "Chat.Read")
    assert teams.scopes({**off, "allow_chats": True, "allow_chat_send": True}) == (
        *base, "Chat.Read", "ChatMessage.Send")
    every = cc.check_config("teams", {**BOTH, "allow_channel_post": True, "allow_chats": True,
                                      "allow_chat_send": True})
    assert teams.scopes(every) == (*base, "ChannelMessage.Read.All", "ChannelMessage.Send",
                                   "Chat.Read", "ChatMessage.Send")
    # A switch counts only as the JSON boolean true.
    assert "ChannelMessage.Send" not in teams.scopes({**off, "allow_channel_post": "true"})
    for config in ({}, every, off):
        assert ("ChannelMessage.Read.All" in teams.scopes(config)) == (
            config.get("allow_channel_read", True) is True)
    # The admin types route lists the scopes a sign-in asks for at the least.
    assert teams.describe()["scopes"] == list(base)



def test_least_config_is_not_shared_state() -> None:
    # A class-level dict would be one object for every instance and caller:
    # a change by one caller would change describe() for all.
    for name in ct.TYPES:
        kind = ct.get_type(name)
        first = kind.least_config()
        assert isinstance(first, dict)
        before = kind.describe()["scopes"]
        first["allow_channel_read"] = True
        first["allow_upload"] = True
        assert kind.least_config() is not first
        assert kind.describe()["scopes"] == before
    assert ct.get_type("teams").least_config() == {"allow_channel_read": False}
    assert ct.get_type("sharepoint").least_config() == {}


def test_sharepoint_scopes() -> None:
    sp = ct.get_type("sharepoint")
    base = (*MS_BASE, "Sites.Read.All")
    assert sp.scopes({}) == (*base, "Files.Read.All")
    assert sp.scopes({"allow_upload": False}) == (*base, "Files.Read.All")
    assert sp.scopes({"allow_upload": True}) == (*base, "Files.ReadWrite.All")
    assert sp.describe()["scopes"] == [*base, "Files.Read.All"]


def test_teams_and_sharepoint_sign_in_kind_actions_and_fields() -> None:
    teams, sp = ct.get_type("teams"), ct.get_type("sharepoint")
    key = ct.get_type("outlook_mail").sign_in_key(BOTH)
    assert teams.sign_in_key(BOTH) == key == sp.sign_in_key(
        {"tenant": TENANT.upper(), "client_id": CLIENT})
    assert teams.kind(BOTH) == sp.kind(BOTH) == "personal"
    assert teams.card_actions == (
        "teams_post_message", "teams_reply_message", "teams_send_chat_message")
    assert sp.card_actions == ("files_upload",)
    assert set(teams.card_actions) | set(sp.card_actions) <= set(ct.CARD_ACTIONS)
    assert teams.actions({}) == ()
    assert teams.actions({"allow_channel_post": True}) == (
        "teams_post_message", "teams_reply_message")
    # No reply without channel reads: its card needs the parent message.
    assert teams.actions({"allow_channel_post": True, "allow_channel_read": False}) == (
        "teams_post_message",)
    assert teams.actions({"allow_chats": True}) == ()
    assert teams.actions({"allow_chats": True, "allow_chat_send": True}) == (
        "teams_send_chat_message",)
    assert sp.actions({}) == () and sp.actions({"allow_upload": True}) == ("files_upload",)
    assert sp.actions({"allow_upload": "true"}) == ()
    fields = {f["key"]: f for f in teams.describe()["fields"]}
    assert list(fields) == ["tenant", "client_id", "allow_channel_read", "allow_channel_post",
                            "allow_chats", "allow_chat_send", "teams", "client_secret"]
    assert fields["teams"]["kind"] == "guids" and fields["client_secret"]["secret"]
    assert fields["tenant"]["required"] and fields["client_id"]["kind"] == "guid"
    fields = {f["key"]: f for f in sp.describe()["fields"]}
    assert list(fields) == ["tenant", "client_id", "allow_upload", "sites", "client_secret"]
    assert fields["sites"]["kind"] == "urls"
    assert teams.describe()["kind_by_auth"] == {"oauth2": "personal"}


def test_teams_and_sharepoint_card_recheck_and_activity_are_the_contracts() -> None:
    from agents.connectors import activity as ca
    from agents.connectors import files_contract as fc
    from agents.connectors import teams_contract as tc

    teams, sp = ct.get_type("teams"), ct.get_type("sharepoint")
    assert teams.activity == tc.ACTIVITY and sp.activity == fc.ACTIVITY
    for activity in (*tc.ACTIVITY, *fc.ACTIVITY):
        assert ca._REGISTRY[activity.tool] is activity
    with pytest.raises(ValueError):
        teams.card("mail_send", {})
    with pytest.raises(ValueError):
        sp.card("teams_post_message", {})
    assert teams.recheck("teams_post_message", {}, {}) == "not_allowed"
    assert sp.recheck("files_upload", {}, {"allow_upload": True}) == "not_allowed"


@pytest.mark.parametrize("switches", [
    {}, {"allow_channel_read": False}, {"allow_channel_post": True},
    {"allow_channel_post": True, "allow_channel_read": False},
    {"allow_chats": True}, {"allow_chats": True, "allow_chat_send": True},
    {"allow_channel_post": True, "allow_chats": True, "allow_chat_send": True},
])
async def test_the_teams_toolset_builds_and_lists_its_tools_per_switch(switches) -> None:
    """The registered ``teams`` type builds its Graph toolset (reads and the
    proposals the switches allow) without a call, and its executor answers
    ``not_allowed`` for an action the configuration no longer allows."""
    from types import SimpleNamespace

    from agents.connectors import teams_contract as tcon

    kind = ct.get_type("teams")
    config = kind.check_config({"tenant": TENANT, "client_id": CLIENT, **switches})
    closers: list[Any] = []
    context = SimpleNamespace(config=config, sign_in_key="connector:microsoft:x",
                              owner="alice@example.com", on_close=closers.append)
    toolset = kind.build_toolset(context)
    assert tuple(toolset.tools) == tcon.tools_for(config)
    assert set(toolset.tools) & set(tcon.SEND_TOOLS) == set(kind.actions(config))
    for close in closers:
        await close()
    for action in set(tcon.SEND_TOOLS) - set(kind.actions(config)):
        assert await kind.execute(action, {}, SimpleNamespace(config=config)) == {
            "outcome": "not_allowed"}


@pytest.mark.parametrize("switches", [
    {}, {"allow_upload": True}, {"allow_upload": False, "sites": ["https://a.sharepoint.com"]},
    {"allow_upload": True, "sites": ["https://a.sharepoint.com/sites/finance"]},
])
async def test_the_sharepoint_toolset_builds_and_lists_its_tools_per_switch(switches) -> None:
    """The registered ``sharepoint`` type builds its Graph toolset (the reads,
    and ``files_upload`` only with ``allow_upload``) without a call, and its
    executor answers ``not_allowed`` for an upload the configuration does not
    allow."""
    from types import SimpleNamespace

    from agents.connectors import files_contract as fcon

    kind = ct.get_type("sharepoint")
    config = kind.check_config({"tenant": TENANT, "client_id": CLIENT, **switches})
    closers: list[Any] = []
    context = SimpleNamespace(config=config, sign_in_key="connector:microsoft:x",
                              owner="alice@example.com", on_close=closers.append)
    toolset = kind.build_toolset(context)
    assert tuple(toolset.tools) == fcon.READ_TOOLS + kind.actions(config)
    for close in closers:
        await close()
    for action in set(fcon.SEND_TOOLS) - set(kind.actions(config)):
        assert await kind.execute(action, {}, SimpleNamespace(config=config)) == {
            "outcome": "not_allowed"}


def test_no_heavy_imports_at_module_level() -> None:
    """config.py and types.py are read by storage and the admin gate: neither
    may load a toolset, the admin module or pydantic-ai at import."""
    import subprocess

    code = ("import sys; import agents.connectors.config, agents.connectors.types; "
            "bad = [m for m in ('agents.admin', 'agents.shared', 'agents.oauth2', "
            "'agents.registry', 'pydantic_ai', 'agents.outlook_tools') if m in sys.modules]; "
            "print(','.join(bad))")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=str(ROOT), env=env, check=True)
    assert out.stdout.strip() == ""
