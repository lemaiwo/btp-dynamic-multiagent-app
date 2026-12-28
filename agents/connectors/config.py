"""The one reading of a connector's fields and of each type's configuration.

The admin gate, storage (``agents.connectors.store``) and the per-turn build
all call these functions, so none accepts what another refuses. A refusal is
a :class:`ConnectorConfigError` whose text is ``<field>: <rule>``: it names
the field and the rule, never a value that was sent (an unknown key is not
named either). Values are stored exactly as checked: nothing is trimmed,
lower-cased or converted; a default is written out (``allow_send: false``,
``max_window_days: 31``) so the stored block says what applies.

Standard library only at import (``agents.bitbucket_config``,
``agents.text_units`` and the Teams and SharePoint contracts, whose pin and
site-URL rules this module applies, are standard library modules themselves): the ``mcp``
check reaches the admin agent gate (``agents.admin.McpServerPayload``) inside
the call, so ``MCP_URL_ALLOWLIST`` and every URL rule of an admin agent's MCP
server apply unchanged without loading the admin module at import.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from agents.bitbucket_config import asks_to_approve
from agents.connectors import files_contract, teams_contract
from agents.text_units import utf16_units


class ConnectorConfigError(ValueError):
    """A refused connector field: ``<field>: <rule>``, never a value."""


CONNECTOR_TYPES = ("mcp", "outlook_mail", "outlook_calendar", "gmail", "agent_tools", "teams",
                   "sharepoint")
# The types that sign in with an OAuth client of their own (a secret each).
OAUTH_CLIENT_TYPES = ("outlook_mail", "outlook_calendar", "gmail", "teams", "sharepoint")
AUDIENCES = ("everyone", "advanced")
MCP_AUTH_MODES = ("jwt", "oauth2", "destination")

SLUG_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")
NAME_MAX = 120
DESCRIPTION_MAX = 500
# The admin agent name rule (`agents.admin.AgentPayload.name`).
AGENT_NAME_RE = re.compile(r"[a-zA-Z0-9_\- ]{1,64}")
# The destination name rule of every built-in (`agents.odata.models`).
DESTINATION_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,200}")
TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
MAX_TOOL_NAMES = 100
GUID_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
# A team pin: the contract's rule (teams_contract.team_allowed reads the pins).
TEAM_ID_RE = teams_contract.TEAM_ID_RE
GOOGLE_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,200}")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN_RE = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
TENANT_DOMAIN_MAX = 64
DOMAIN_MAX = 253
MAX_DOMAINS = 20
# A multi-tenant authority signs in any account; one tenant per entry.
# The multi-tenant aliases, and the consumers tenant by its id (Microsoft's
# personal accounts), compared lower-cased.
RESERVED_TENANTS = ("common", "consumers", "organizations",
                    "9188040d-6c67-4c5b-b112-36a304b66dad")
WINDOW_DAYS_DEFAULT = 31
WINDOW_DAYS_MAX = 62
URL_MAX = 2000
OAUTH_TEXT_MAX = 512
SECRET_MAX = 2048

# The built-ins an agent offered as a connector may not hold (decision 4 of
# the design): plain strings, so this module loads no toolset; a test holds
# them to the modules' own constants.
NEVER_URLS = frozenset({"builtin:hana", "builtin:ariba", "builtin:reconcile"})
APPROVING_URL = "builtin:bitbucket"
WRITING_URL = "builtin:odata"
SENDING_URLS = frozenset({
    "builtin:outlook", "builtin:gmail", "builtin:teams", "builtin:slack", "builtin:smtp",
})
# Every other built-in write switch (the team lead's rule, in the safe
# direction: nothing leaves without a confirmation card, and the
# ``agent_tools`` type has none). Checked in this order, per entry.
WRITE_SWITCHES: dict[str, tuple[str, ...]] = {
    "builtin:git": ("allow_push", "allow_pull_request"),
    "builtin:jira": ("allow_comment",),
    "builtin:bitbucket": ("allow_comment",),
    "builtin:sharepoint": ("allow_upload",),
}

_UNKNOWN_KEY = "config: holds a key this type does not know"
_NO_SECRET = "secret: this connector takes no secret"


# ---------------------------------------------------------------------------
# Small rules
# ---------------------------------------------------------------------------
def _refuse(message: str) -> ConnectorConfigError:
    return ConnectorConfigError(message)


def _has_bad_char(text: str, allowed: str = "") -> bool:
    """Control, format, surrogate or line / paragraph separator characters,
    except those in ``allowed``."""
    return any(
        ch not in allowed and unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp")
        for ch in text
    )


def _strict_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise _refuse(f"{field}: must be true or false")
    return value


def _only_keys(config: dict[str, Any], allowed: tuple[str, ...]) -> None:
    if set(config) - set(allowed):
        raise _refuse(_UNKNOWN_KEY)


def _is_domain(value: Any, max_len: int) -> bool:
    return (
        isinstance(value, str) and 0 < len(value) <= max_len
        and DOMAIN_RE.fullmatch(value) is not None
    )


# ---------------------------------------------------------------------------
# The entry's own fields
# ---------------------------------------------------------------------------
def check_slug(value: Any) -> str:
    """``^[a-z][a-z0-9_]{0,23}$``: the prefix of every tool of the entry."""
    if not isinstance(value, str) or SLUG_RE.fullmatch(value) is None:
        raise _refuse(
            "slug: must start with a lower-case letter and hold at most 24 "
            "lower-case letters, digits and underscores")
    return value


def check_type(value: Any) -> str:
    if value not in CONNECTOR_TYPES:
        raise _refuse(f"type: must be one of {', '.join(CONNECTOR_TYPES)}")
    return value


def check_audience(value: Any) -> str:
    if value not in AUDIENCES:
        raise _refuse("audience: must be everyone or advanced")
    return value


def check_enabled(value: Any) -> bool:
    return _strict_bool(value, "enabled")


def check_name(value: Any) -> str:
    """One line of 1 to 120 UTF-16 code units (``String(120)``, as HANA
    counts it), no edge whitespace, no control or format character."""
    if not isinstance(value, str):
        raise _refuse("name: must be text")
    if not value.strip():
        raise _refuse("name: must not be empty")
    if value != value.strip():
        raise _refuse("name: must not begin or end with whitespace")
    if _has_bad_char(value):
        raise _refuse("name: must be one line without control or format characters")
    if utf16_units(value) > NAME_MAX:
        raise _refuse(f"name: must be at most {NAME_MAX} characters")
    return value


def check_description(value: Any) -> str:
    """0 to 500 UTF-16 code units; line feeds and tabs allowed inside."""
    if not isinstance(value, str):
        raise _refuse("description: must be text")
    if value != value.strip():
        raise _refuse("description: must not begin or end with whitespace")
    if _has_bad_char(value, allowed="\n\t"):
        raise _refuse(
            "description: must not hold control or format characters other than "
            "line feeds and tabs")
    if utf16_units(value) > DESCRIPTION_MAX:
        raise _refuse(f"description: must be at most {DESCRIPTION_MAX} characters")
    return value


# ---------------------------------------------------------------------------
# Type configurations
# ---------------------------------------------------------------------------
def check_config(type_: str, config: Any) -> dict[str, Any]:
    """The cleaned configuration of a connector of ``type_`` (checked by
    :func:`check_type` first), or a :class:`ConnectorConfigError`."""
    check_type(type_)
    if not isinstance(config, dict):
        raise _refuse("config: must be an object")
    return _CHECKS[type_](config)


def _tenant(value: Any) -> str:
    ok = isinstance(value, str) and value.lower() not in RESERVED_TENANTS and (
        GUID_RE.fullmatch(value) is not None or _is_domain(value, TENANT_DOMAIN_MAX)
    )
    if not ok:
        raise _refuse(
            "config.tenant: must be a tenant id (GUID) or a verified domain; common, "
            "consumers and organizations are refused")
    return value


def _microsoft_client_id(value: Any) -> str:
    if not isinstance(value, str) or GUID_RE.fullmatch(value) is None:
        raise _refuse("config.client_id: must be the application (client) id, a GUID")
    return value


def _domains(config: dict[str, Any], key: str) -> list[str] | None:
    """An optional list of 1 to 20 distinct lower-case domain names; an
    absent key or an empty list is none."""
    value = config.get(key)
    if value is None or value == []:
        return None
    if not isinstance(value, list):
        raise _refuse(f"config.{key}: must be a list of domains")
    if len(value) > MAX_DOMAINS:
        raise _refuse(f"config.{key}: at most {MAX_DOMAINS} domains")
    seen: set[str] = set()
    for i, item in enumerate(value):
        if not _is_domain(item, DOMAIN_MAX):
            raise _refuse(f"config.{key}[{i}]: must be a lower-case domain name")
        if item in seen:
            raise _refuse(f"config.{key}[{i}]: listed twice")
        seen.add(item)
    return list(value)


def _check_outlook_mail(config: dict[str, Any]) -> dict[str, Any]:
    _only_keys(config, ("tenant", "client_id", "allow_send", "recipient_domains"))
    cleaned: dict[str, Any] = {
        "tenant": _tenant(config.get("tenant")),
        "client_id": _microsoft_client_id(config.get("client_id")),
        "allow_send": _strict_bool(config.get("allow_send", False), "config.allow_send"),
    }
    domains = _domains(config, "recipient_domains")
    if domains:
        cleaned["recipient_domains"] = domains
    return cleaned


def _check_outlook_calendar(config: dict[str, Any]) -> dict[str, Any]:
    _only_keys(config, ("tenant", "client_id", "allow_write", "attendee_domains",
                        "max_window_days"))
    days = config.get("max_window_days", WINDOW_DAYS_DEFAULT)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= WINDOW_DAYS_MAX:
        raise _refuse(
            f"config.max_window_days: must be a whole number from 1 to {WINDOW_DAYS_MAX}")
    cleaned: dict[str, Any] = {
        "tenant": _tenant(config.get("tenant")),
        "client_id": _microsoft_client_id(config.get("client_id")),
        "allow_write": _strict_bool(config.get("allow_write", False), "config.allow_write"),
    }
    domains = _domains(config, "attendee_domains")
    if domains:
        cleaned["attendee_domains"] = domains
    cleaned["max_window_days"] = days
    return cleaned


def _check_gmail(config: dict[str, Any]) -> dict[str, Any]:
    _only_keys(config, ("client_id", "allow_send", "recipient_domains"))
    client_id = config.get("client_id")
    if not isinstance(client_id, str) or GOOGLE_CLIENT_ID_RE.fullmatch(client_id) is None:
        raise _refuse(
            "config.client_id: must be 1 to 200 letters, digits, dots, hyphens and "
            "underscores")
    cleaned: dict[str, Any] = {
        "client_id": client_id,
        "allow_send": _strict_bool(config.get("allow_send", False), "config.allow_send"),
    }
    domains = _domains(config, "recipient_domains")
    if domains:
        cleaned["recipient_domains"] = domains
    return cleaned


def _pin_list(config: dict[str, Any], key: str, what: str, limit: int) -> list[Any] | None:
    """An optional pin list: absent, ``None`` or ``[]`` is none; else a list
    of at most ``limit`` items (each checked by the caller)."""
    value = config.get(key)
    if value is None or value == []:
        return None
    if not isinstance(value, list):
        raise _refuse(f"config.{key}: must be a list of {what}")
    if len(value) > limit:
        raise _refuse(f"config.{key}: at most {limit} {key}")
    return value


def _check_teams(config: dict[str, Any]) -> dict[str, Any]:
    """``allow_channel_read`` is written out (absent: ``true``, the default
    ``teams_contract.channel_reads`` reads); ``teams`` pins are lower-case
    GUIDs, as ``teams_contract.team_allowed`` compares them."""
    _only_keys(config, ("tenant", "client_id", "allow_channel_read", "allow_channel_post",
                        "allow_chats", "allow_chat_send", "teams"))
    cleaned: dict[str, Any] = {
        "tenant": _tenant(config.get("tenant")),
        "client_id": _microsoft_client_id(config.get("client_id")),
    }
    for key, default in (("allow_channel_read", True), ("allow_channel_post", False),
                         ("allow_chats", False), ("allow_chat_send", False)):
        cleaned[key] = _strict_bool(config.get(key, default), f"config.{key}")
    if cleaned["allow_chat_send"] and not cleaned["allow_chats"]:
        raise _refuse("config.allow_chat_send: requires config.allow_chats")
    pins = _pin_list(config, "teams", "team ids", teams_contract.MAX_TEAMS_PINS)
    if pins:
        seen: set[str] = set()
        for i, item in enumerate(pins):
            if not isinstance(item, str) or TEAM_ID_RE.fullmatch(item) is None:
                raise _refuse(f"config.teams[{i}]: must be a team id (a lower-case GUID)")
            if item in seen:
                raise _refuse(f"config.teams[{i}]: listed twice")
            seen.add(item)
        cleaned["teams"] = list(pins)
    return cleaned


def _check_sharepoint(config: dict[str, Any]) -> dict[str, Any]:
    """A site is checked by ``files_contract.is_site_url`` (the rule the tools
    apply), distinct case-insensitively."""
    _only_keys(config, ("tenant", "client_id", "allow_upload", "sites"))
    cleaned: dict[str, Any] = {
        "tenant": _tenant(config.get("tenant")),
        "client_id": _microsoft_client_id(config.get("client_id")),
        "allow_upload": _strict_bool(config.get("allow_upload", False), "config.allow_upload"),
    }
    sites = _pin_list(config, "sites", "site URLs", files_contract.MAX_SITE_PINS)
    if sites:
        seen: set[str] = set()
        for i, item in enumerate(sites):
            if not files_contract.is_site_url(item):
                raise _refuse(f"config.sites[{i}]: {files_contract.SITE_URL_RULE}")
            if item.lower() in seen:
                raise _refuse(f"config.sites[{i}]: listed twice")
            seen.add(item.lower())
        cleaned["sites"] = list(sites)
    return cleaned


def _check_agent_tools(config: dict[str, Any]) -> dict[str, Any]:
    _only_keys(config, ("agent",))
    agent = config.get("agent")
    if not isinstance(agent, str) or AGENT_NAME_RE.fullmatch(agent) is None \
            or agent != agent.strip():
        raise _refuse("config.agent: must be the name of an admin agent")
    return {"agent": agent}


# --- mcp ---------------------------------------------------------------------
_MCP_KEYS = ("url", "auth_mode", "oauth", "destination", "user_context", "direct_tools",
             "hidden_tools")
_MANUAL_OAUTH_KEYS = ("authorize_url", "token_url", "client_id", "scope")
_OAUTH_RULE = ('config.oauth: must be {"dcr": true}, or authorize_url, token_url and '
               "client_id with an optional scope")


def _oauth_block(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _refuse(_OAUTH_RULE)
    if "dcr" in value:
        if value != {"dcr": True}:
            raise _refuse(_OAUTH_RULE)
        return {"dcr": True}
    if set(value) - set(_MANUAL_OAUTH_KEYS):
        raise _refuse(_OAUTH_RULE)
    cleaned: dict[str, Any] = {}
    for key in ("authorize_url", "token_url", "client_id"):
        text = value.get(key)
        if not isinstance(text, str) or not text or len(text) > OAUTH_TEXT_MAX \
                or text != text.strip() or _has_bad_char(text):
            raise _refuse(_OAUTH_RULE)
        cleaned[key] = text
    scope = value.get("scope")
    if scope is not None:
        if not isinstance(scope, str) or len(scope) > OAUTH_TEXT_MAX or _has_bad_char(scope):
            raise _refuse(_OAUTH_RULE)
        if scope.strip():
            cleaned["scope"] = scope
    return cleaned


def _tool_names(config: dict[str, Any], key: str) -> list[str]:
    value = config.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise _refuse(f"config.{key}: must be a list of tool names")
    if len(value) > MAX_TOOL_NAMES:
        raise _refuse(f"config.{key}: at most {MAX_TOOL_NAMES} tool names")
    seen: set[str] = set()
    for i, name in enumerate(value):
        if not isinstance(name, str) or TOOL_NAME_RE.fullmatch(name) is None:
            raise _refuse(
                f"config.{key}[{i}]: must be a tool name of 1 to 64 letters, digits, _ . -")
        if name in seen:
            raise _refuse(f"config.{key}[{i}]: listed twice")
        seen.add(name)
    return list(value)


def _agent_gate(url: str, mode: str, oauth: dict[str, Any] | None) -> str:
    """The URL rules of an admin agent's MCP server, by the admin gate itself
    (`agents.admin.McpServerPayload`): https, no userinfo or fragment, a host,
    ``MCP_URL_ALLOWLIST`` (or a BTP host) for a server that receives a token,
    the authorization server's endpoints. Answers the URL as that gate stores
    it. Its refusals name the rule, never the URL; only the rule is kept."""
    from pydantic import ValidationError

    from agents.admin import McpServerPayload

    try:
        payload = McpServerPayload.model_validate(
            {"url": url, "auth_mode": mode, "oauth": oauth})
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        message = str(errors[0].get("msg") or "") if errors else ""
        message = message.removeprefix("Value error, ")
        raise _refuse(f"config: {message or 'the server entry is not valid'}") from None
    return payload.url


def _check_mcp(config: dict[str, Any]) -> dict[str, Any]:
    _only_keys(config, _MCP_KEYS)
    url = config.get("url")
    if not isinstance(url, str) or not url.strip():
        raise _refuse("config.url: required")
    if len(url) > URL_MAX:
        raise _refuse(f"config.url: must be at most {URL_MAX:,} characters")
    if url.strip().lower().startswith("builtin"):
        raise _refuse("config.url: a builtin: toolset cannot be a connector")
    mode = config.get("auth_mode")
    if mode not in MCP_AUTH_MODES:
        raise _refuse("config.auth_mode: must be jwt, oauth2 or destination")
    if "oauth" in config and mode != "oauth2":
        raise _refuse("config.oauth: only with auth_mode oauth2")
    for key in ("destination", "user_context"):
        if key in config and mode != "destination":
            raise _refuse(f"config.{key}: only with auth_mode destination")
    cleaned: dict[str, Any] = {}
    oauth: dict[str, Any] | None = None
    if mode == "oauth2":
        oauth = _oauth_block(config.get("oauth"))
        gate_url = _agent_gate(url, mode, oauth)
    elif mode == "destination":
        destination = config.get("destination")
        if not isinstance(destination, str) or DESTINATION_NAME_RE.fullmatch(destination) is None:
            raise _refuse(
                "config.destination: must be a destination name of 1 to 200 letters, "
                "digits, _ . -")
        user_context = _strict_bool(config.get("user_context", False), "config.user_context")
        gate_url = _agent_gate(url, mode, {"destination": destination,
                                           "user_context": user_context})
        cleaned["destination"] = destination
        if user_context:
            cleaned["user_context"] = True
    else:
        gate_url = _agent_gate(url, mode, None)
    direct = _tool_names(config, "direct_tools")
    hidden = _tool_names(config, "hidden_tools")
    for i, name in enumerate(hidden):
        if name in direct:
            raise _refuse(f"config.hidden_tools[{i}]: also listed in direct_tools")
    out: dict[str, Any] = {"url": gate_url, "auth_mode": mode}
    if oauth is not None:
        out["oauth"] = oauth
    out.update(cleaned)
    if direct:
        out["direct_tools"] = direct
    if hidden:
        out["hidden_tools"] = hidden
    return out


_CHECKS = {
    "mcp": _check_mcp,
    "outlook_mail": _check_outlook_mail,
    "outlook_calendar": _check_outlook_calendar,
    "gmail": _check_gmail,
    "agent_tools": _check_agent_tools,
    "teams": _check_teams,
    "sharepoint": _check_sharepoint,
}


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------
def needs_secret(type_: str, config: dict[str, Any]) -> bool:
    """Whether an entry of this (cleaned) configuration signs in with a client
    secret of its own: the OAuth client types (``OAUTH_CLIENT_TYPES``), and an
    ``mcp`` entry on a manually registered oauth2 client."""
    if type_ in OAUTH_CLIENT_TYPES:
        return True
    if type_ == "mcp" and config.get("auth_mode") == "oauth2":
        oauth = config.get("oauth")
        return isinstance(oauth, dict) and not oauth.get("dcr")
    return False


def check_secret(type_: str, config: dict[str, Any], secret: Any) -> dict[str, Any] | None:
    """The cleaned secret block, exactly ``{"client_secret": <text>}``, or
    None when none was sent. A secret for an entry that takes none is
    refused; whether one is required is the store's decision (an entry that
    needs one is enabled only with one)."""
    if not needs_secret(type_, config):
        if secret is not None:
            raise _refuse(_NO_SECRET)
        return None
    if secret is None:
        return None
    if not isinstance(secret, dict) or set(secret) != {"client_secret"}:
        raise _refuse("secret: must be an object with client_secret and nothing else")
    value = secret["client_secret"]
    if (
        not isinstance(value, str) or not value or len(value) > SECRET_MAX
        or any(ch.isspace() for ch in value) or _has_bad_char(value)
    ):
        raise _refuse(
            "secret.client_secret: must be 1 to 2,048 characters without control "
            "characters or blanks")
    return {"client_secret": value}


# ---------------------------------------------------------------------------
# agent_tools: what the offered agent may hold
# ---------------------------------------------------------------------------
def url_of(server: dict[str, Any]) -> str:
    """A server entry's URL in the one spelling the rules compare (also read
    by ``agents/webchat/dashboard_rules.py``)."""
    return str(server.get("url") or "").strip().rstrip("/").lower()


def switch_on(oauth: Any, key: str) -> bool:
    """A switch that holds anything but ``false`` / nothing: a hand-written
    ``"true"`` must not read as off (as `asks_to_approve` reads one)."""
    return isinstance(oauth, dict) and oauth.get(key) is not None and oauth.get(key) is not False


_url_of = url_of  # the older private names
_switch_on = switch_on


def agent_tools_problem(servers: Any) -> str | None:
    """Why an agent holding ``servers`` may not be offered as a connector, as
    a fixed rule text, or None. The never-connectors of decision 4 (an entry
    of ``builtin:hana``, an approving ``builtin:bitbucket``, ``builtin:ariba``,
    ``builtin:odata`` with ``allow_write``, ``builtin:reconcile``) and an
    entry that sends (``allow_send`` on outlook, gmail, teams, slack, smtp)
    or holds any other write switch (`WRITE_SWITCHES`: git push and pull
    requests, Jira and Bitbucket comments, SharePoint uploads): the
    ``agent_tools`` type has no confirmation card. Any spelling of a URL; a
    switch counts unless it is ``false`` or absent."""
    for server in servers if isinstance(servers, list) else []:
        if not isinstance(server, dict):
            continue
        url = _url_of(server)
        oauth = server.get("oauth")
        rule: str | None = None
        if url in NEVER_URLS:
            rule = f"a {url} entry"
        elif url == APPROVING_URL and asks_to_approve(oauth):
            rule = f"a {url} entry that approves"
        elif url == WRITING_URL and _switch_on(oauth, "allow_write"):
            rule = f"a {url} entry with allow_write"
        elif url in SENDING_URLS and _switch_on(oauth, "allow_send"):
            rule = f"a {url} entry with allow_send"
        else:
            switch = next((key for key in WRITE_SWITCHES.get(url, ())
                           if _switch_on(oauth, key)), None)
            if switch is not None:
                rule = f"a {url} entry with {switch}"
        if rule is not None:
            return f"an agent offered as a connector may not hold {rule}"
    return None
