"""The sign-in of a connector and its status for one user.

**The spec of a sign-in key** (:func:`spec_for_key`). A ``connector:`` key
(``types.ConnectorType.sign_in_key``: one per OAuth client, so mail and
calendar on one app registration share it) answers the ``oauth`` spec that
``agents.oauth2`` builds its client from: the provider's authorize and token
endpoints, the client id and secret of the entry, and as ``scope`` the union
of the scopes of every admin-enabled entry of that key, in a stable order,
so one consent covers every entry the token serves. ``agents.oauth2
.find_oauth_spec`` asks here for a ``connector:`` key, and for a URL key after
the admin agents (:func:`mcp_spec_for_url`: an ``mcp`` entry on ``oauth2``
keys by its normalized URL, as an agent's server does, so one sign-in serves
both). The spec holds the client secret: it is handed to the token request
and nothing else (never an answer or a log line).

**Status** (:func:`status_for`), derived, never stored: ``not_enabled`` (the
user did not enable the entry), ``single_sign_on`` / ``shared`` /
``agent_tools`` by the entry's kind, ``unavailable`` (enabled by the
user, no longer offered to them: listed so it can be removed), and for a personal entry
``needs_sign_in`` (no token), ``sign_in_expired`` (expired and nothing to
refresh with), ``needs_consent`` (the stored scope is non-empty and lacks one
the entry needs: compared case-insensitively, Graph's resource prefix
dropped, the OpenID scopes that providers do not echo ignored) or
``connected`` (valid or refreshable), with the stored account label.

**The account label** ("Connected as ..."): after a completed sign-in
``/oauth/callback`` calls :func:`record_account_label`, which reads the
provider's own answer with the new token (Graph ``GET /me`` ``mail`` else
``userPrincipalName``; Gmail ``users/me/profile`` ``emailAddress``), removes
control, format, surrogate and line / paragraph separator characters, trims
and cuts it to 255 UTF-16 code units (HANA's count). Best effort: a failure
stores no label (never the previous account's) and is logged by exception
class or status only. A token refresh never touches the label.

**Disconnect** (:func:`disconnect`) deletes the caller's token of the
entry's sign-in key (every entry of that key loses it) and expires the
caller's pending confirmations of those entries (``expired`` /
``disconnected``). Nothing is revoked at the provider.
"""

from __future__ import annotations

import json
import logging
import os
import unicodedata
from typing import Any

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agents.auth import current_principal
from agents.connectors import confirm_outcomes
from agents.connectors import store as cs
from agents.connectors.types import get_type
from agents.db import (
    Connector,
    McpOAuthToken,
    SessionLocal,
    get_user_tokens,
)
from agents.text_units import cut_utf16, utf16_units

logger = logging.getLogger(__name__)

SWITCH_ENV = "CHAT_CONNECTORS"
CONNECTOR_PREFIX = "connector:"
MICROSOFT_PREFIX = "connector:microsoft:"
GOOGLE_PREFIX = "connector:google:"

MICROSOFT_LOGIN = "https://login.microsoftonline.com"
GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
# Google hands out a refresh token only with these two parameters.
GOOGLE_OFFLINE = "access_type=offline&prompt=consent"
GRAPH_ME = "https://graph.microsoft.com/v1.0/me"
GRAPH_ME_PARAMS = {"$select": "mail,userPrincipalName"}
GMAIL_PROFILE = "https://gmail.googleapis.com/gmail/v1/users/me/profile"

LABEL_MAX_UNITS = 255
LABEL_TIMEOUT_SECONDS = 10.0
LABEL_MAX_BYTES = 64 * 1024
DISCONNECTED_OUTCOME = "disconnected"
# An entry the user enabled that is no longer offered to them.
UNAVAILABLE = "unavailable"

# Providers do not always echo these in a token answer's ``scope``.
_UNECHOED = frozenset({"offline_access", "openid", "profile", "email"})
_GRAPH_RESOURCE = "https://graph.microsoft.com/"
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

# Tests set an httpx transport here; None is the network.
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None


def connectors_enabled() -> bool:
    """Whether the connector library is on for the web chat: off only for
    ``CHAT_CONNECTORS`` exactly ``0``. Read at every call."""
    return os.environ.get(SWITCH_ENV) != "0"


# ---------------------------------------------------------------------------
# The spec of a sign-in key
# ---------------------------------------------------------------------------
async def _enabled_entries(session: AsyncSession) -> list[Connector]:
    result = await session.execute(
        select(Connector).where(Connector.enabled == 1).order_by(Connector.slug))
    return list(result.scalars().all())


def _provider_endpoints(key: str, config: dict[str, Any]) -> tuple[str, str] | None:
    if key.startswith(MICROSOFT_PREFIX):
        tenant = str(config.get("tenant") or "")
        if not tenant:
            return None
        base = f"{MICROSOFT_LOGIN}/{tenant}/oauth2/v2.0"
        return f"{base}/authorize", f"{base}/token"
    if key.startswith(GOOGLE_PREFIX):
        return f"{GOOGLE_AUTHORIZE}?{GOOGLE_OFFLINE}", GOOGLE_TOKEN
    return None


def _scope_union(entries: list[tuple[Connector, dict[str, Any]]]) -> list[str]:
    seen: dict[str, str] = {}
    for row, config in entries:
        for scope in get_type(row.type).scopes(config):
            seen.setdefault(scope.lower(), scope)
    return list(seen.values())


async def spec_for_key(server_key: str) -> dict[str, Any] | None:
    """The ``oauth`` spec of a ``connector:`` sign-in key (see the module
    docstring), or None when no admin-enabled entry signs in under it."""
    if not server_key.startswith(CONNECTOR_PREFIX):
        return None
    async with SessionLocal() as session:
        entries = []
        for row in await _enabled_entries(session):
            if cs.sign_in_key_of(row) == server_key:
                entries.append((row, cs.config_of(row)))
        if not entries:
            return None
        secret: str | None = None
        for row, _config in entries:
            stored = await cs.secret_of(session, row.id)
            if stored and isinstance(stored.get("client_secret"), str):
                secret = stored["client_secret"]
                break
    first_config = entries[0][1]
    endpoints = _provider_endpoints(server_key, first_config)
    if endpoints is None:
        return None
    return {
        "authorize_url": endpoints[0],
        "token_url": endpoints[1],
        "client_id": str(first_config.get("client_id") or ""),
        "client_secret": secret or "",
        "scope": " ".join(_scope_union(entries)),
    }


async def mcp_spec_for_url(server_key: str) -> dict[str, Any] | None:
    """The ``oauth`` spec of an admin-enabled ``mcp`` entry on ``oauth2``
    whose normalized URL is ``server_key`` (its stored client secret added
    for a manual client), or None."""
    if server_key.startswith(CONNECTOR_PREFIX):
        return None
    async with SessionLocal() as session:
        for row in await _enabled_entries(session):
            if row.type != "mcp" or cs.sign_in_key_of(row) != server_key:
                continue
            oauth = cs.config_of(row).get("oauth")
            if not isinstance(oauth, dict):
                continue
            if oauth.get("dcr"):
                return dict(oauth)
            stored = await cs.secret_of(session, row.id) or {}
            secret = stored.get("client_secret")
            return {**oauth, "client_secret": secret if isinstance(secret, str) else ""}
    return None


# ---------------------------------------------------------------------------
# Whose token
# ---------------------------------------------------------------------------
OWNER_MAX_UNITS = 255  # mcp_oauth_states / mcp_oauth_tokens.user_id: String(255)


def token_owner() -> str | None:
    """The key of the caller's sign-in and tokens: the raw ``current_principal``,
    the form ``agents.oauth2`` uses at ``/oauth/callback`` (it compares the
    flow's user with it) and at run time (``PerUserOAuth2Auth`` reads tokens by
    it), and which the per-user MCP servers share.

    The connector rows (``chat_user_connectors``, ``chat_confirmations``) are
    keyed by ``webchat.store.caller()`` instead. The two are equal for every
    principal of 1 to 255 characters (UTF-16 code units, as HANA counts),
    except one that itself starts with ``sha256:`` (the row form hashes it;
    both sides stay consistent in themselves). A longer principal has no owner
    (None): it does not fit the token column, so the sign-in route refuses it
    with a fixed page before any flow is stored (never a token under another
    key), its connectors never read as signed in, and Disconnect deletes no
    token but still expires the caller's pending confirmations. None also when
    no principal is bound."""
    principal = current_principal.get()
    if not principal or utf16_units(principal) > OWNER_MAX_UNITS:
        return None
    return principal


async def authorize_url(row: Connector, *, owner: str, base_url: str) -> str | None:
    """A fresh authorize URL for the entry's sign-in, with a state bound to
    ``owner`` (:func:`token_owner`; ``agents.oauth2.begin_authorization``);
    None when the entry has no sign-in or its key has no spec."""
    from agents import oauth2

    key = cs.sign_in_key_of(row)
    if not key:
        return None
    spec = await oauth2.find_oauth_spec(key)
    if spec is None:
        return None
    config = await oauth2.resolve_config(key, spec)
    return await oauth2.begin_authorization(key, config, user_id=owner, base_url=base_url)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def _scope_name(scope: str) -> str:
    lowered = scope.lower()
    if lowered.startswith(_GRAPH_RESOURCE):
        lowered = lowered[len(_GRAPH_RESOURCE):]
    return lowered


# Microsoft Graph names a permission's write form by replacing ``Read`` with
# ``ReadWrite``; the write form includes the read. Only these three suffixes
# (2.67.0: ``Files.ReadWrite.All`` serves ``Files.Read.All``).
_GRAPH_WIDER = ((".read", ".readwrite"), (".read.shared", ".readwrite.shared"),
                (".read.all", ".readwrite.all"))


def _served(name: str, granted: set[str], *, graph: bool) -> bool:
    if name in granted:
        return True
    if graph:
        for narrow, wide in _GRAPH_WIDER:
            if name.endswith(narrow) and name[:-len(narrow)] + wide in granted:
                return True
    return False


def lacks_consent(stored_scope: str | None, needed: tuple[str, ...], *,
                  server_key: str | None = None) -> bool:
    """True when a stored scope is non-empty and lacks one of ``needed``.

    For a Microsoft sign-in key (``server_key``) a granted ``<X>.ReadWrite``
    serves a wanted ``<X>.Read``, ``<X>.ReadWrite.Shared`` a wanted
    ``<X>.Read.Shared`` and ``<X>.ReadWrite.All`` a wanted ``<X>.Read.All``
    (Graph's naming), so switching an entry's writes off
    asks no new sign-in for the narrower permission. Nothing else is inferred,
    and never for another key (the names are compared as stored)."""
    granted = {_scope_name(s) for s in (stored_scope or "").split()}
    if not granted:
        return False
    graph = bool(server_key) and server_key.startswith(MICROSOFT_PREFIX)
    return any(not _served(_scope_name(s), granted, graph=graph) for s in needed
               if _scope_name(s) not in _UNECHOED)


def status_for(row: Connector, *, enabled: bool,
               token: McpOAuthToken | None) -> tuple[str, str, str | None]:
    """``(kind, status, account)`` of an entry for one user; ``token`` is the
    user's row of the entry's sign-in key (None when there is none)."""
    from agents.oauth2 import _classify_token

    kind_type = get_type(row.type)
    config = cs.config_of(row)
    kind = kind_type.kind(config)
    if not enabled:
        return kind, "not_enabled", None
    if kind != "personal":
        return kind, kind, None
    verdict, _expires = _classify_token(token)
    if verdict == "none":
        return kind, "needs_sign_in", None
    if verdict == "expired":
        return kind, "sign_in_expired", None
    if lacks_consent(token.scope, kind_type.scopes(config),
                     server_key=cs.sign_in_key_of(row)):
        return kind, "needs_consent", None
    return kind, "connected", token.account_label


def _readable(row: Connector) -> bool:
    try:
        get_type(row.type)
    except ValueError:
        return False
    return True


async def _visible(session: AsyncSession, advanced: bool) -> list[Connector]:
    rows = [r for r in await _enabled_entries(session) if _readable(r)]
    return [r for r in rows if advanced or r.audience == "everyone"]


async def _items(session: AsyncSession, owner: str | None, rows: list[Connector],
                 visible: list[Connector], enabled: set[str]) -> list[dict[str, Any]]:
    offered = {r.id for r in visible}
    keys = {r.id: cs.sign_in_key_of(r) for r in visible}
    tokens = (await get_user_tokens(session, owner, sorted({k for k in keys.values() if k}))
              if owner else {})
    out = []
    for row in rows:
        key = keys.get(row.id)
        if row.id in offered:
            kind, status, account = status_for(
                row, enabled=row.id in enabled, token=tokens.get(key) if key else None)
        else:
            # Enabled once, no longer offered (switched off by the admin, or an
            # audience the caller's role no longer reaches): listed so it can
            # be removed, never used.
            kind = get_type(row.type).kind(cs.config_of(row))
            status, account = UNAVAILABLE, None
        out.append({
            "id": row.id,
            "slug": row.slug,
            "type": row.type,
            "connector_type": row.type,
            "name": row.name,
            "description": row.description,
            "audience": row.audience,
            "kind": kind,
            "enabled": row.id in enabled,
            "status": status,
            "account": account,
            "shares_sign_in": [o.id for o in visible
                               if key and o.id != row.id and keys.get(o.id) == key],
        })
    return out


async def user_items(session: AsyncSession, principal: str, *, advanced: bool,
                     owner: str | None) -> list[dict[str, Any]]:
    """Every entry the caller may list (admin-enabled, audience allowed), plus
    those the caller enabled that are no longer offered (status
    ``unavailable``), by slug, as the ``Item`` of ``GET /chat/api/my/connectors``.
    ``principal`` keys the enablements (``webchat.store.caller()``), ``owner``
    the tokens (:func:`token_owner`)."""
    visible = await _visible(session, advanced)
    enabled = await cs.user_enabled_ids(session, principal)
    offered = {r.id for r in visible}
    gone = [r for r in await cs.list_connectors(session)
            if r.id in enabled and r.id not in offered and _readable(r)]
    rows = sorted([*visible, *gone], key=lambda r: r.slug)
    return await _items(session, owner, rows, visible, enabled)


async def visible_entry(session: AsyncSession, connector_id: str, *,
                        advanced: bool) -> Connector | None:
    """The entry when the caller may see it, else None."""
    for row in await _visible(session, advanced):
        if row.id == connector_id:
            return row
    return None


async def user_item(session: AsyncSession, principal: str, connector_id: str, *,
                    advanced: bool, owner: str | None,
                    unavailable_ok: bool = False) -> dict[str, Any]:
    """One ``Item``; ``ConnectorNotFound`` for an entry the caller may not see,
    unless the caller enabled it (``unavailable``) or ``unavailable_ok`` (the
    answer of the caller's own change, which the store already allowed)."""
    visible = await _visible(session, advanced)
    enabled = await cs.user_enabled_ids(session, principal)
    row = next((r for r in visible if r.id == connector_id), None)
    if row is None and (connector_id in enabled or unavailable_ok):
        row = await cs.get_connector(session, connector_id)
        if row is not None and not _readable(row):
            row = None
    if row is None:
        raise cs.ConnectorNotFound(cs.NOT_FOUND)
    return (await _items(session, owner, [row], visible, enabled))[0]


def connector_part(row: Connector, status: str) -> dict[str, Any]:
    """The ``connector`` part / event of a turn (a "Sign in" prompt): the
    entry, its type (the web chat shows the mail and calendar notice by it)
    and the status that keeps it from the turn."""
    return {"connector_id": row.id, "name": row.name, "status": status,
            "connector_type": row.type}


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------
async def disconnect(session: AsyncSession, principal: str, connector_id: str, *,
                     advanced: bool, owner: str | None) -> list[str]:
    """Delete the caller's token (``owner``, :func:`token_owner`; none when
    None) of the entry's sign-in key and expire their pending confirmations
    (``principal``, the row form) of every entry of that key; answers the ids
    of the entries the caller may see that the sign-in served (``[]`` for an
    entry without a sign-in). ``ConnectorNotFound`` for an entry the caller
    may not see."""
    row = await visible_entry(session, connector_id, advanced=advanced)
    if row is None and connector_id in await cs.user_enabled_ids(session, principal):
        row = await cs.get_connector(session, connector_id)  # unavailable: still removable
    if row is None:
        raise cs.ConnectorNotFound(cs.NOT_FOUND)
    key = cs.sign_in_key_of(row)
    if not key:
        return []
    every = [r for r in await cs.list_connectors(session) if cs.sign_in_key_of(r) == key]
    if owner:
        await session.execute(delete(McpOAuthToken).where(
            McpOAuthToken.user_id == owner, McpOAuthToken.server_key == key))
    ids = [r.id for r in every]
    # In the token delete's transaction: a sign-in that is gone leaves no card
    # that could still be confirmed, and a failed expiry keeps the sign-in.
    await confirm_outcomes.expire_pending(session, connector_ids=ids, principal=principal,
                                          outcome=DISCONNECTED_OUTCOME, commit=False)
    await session.commit()
    visible = {r.id for r in await _visible(session, advanced)}
    return [i for i in ids if i in visible]


# ---------------------------------------------------------------------------
# The account label
# ---------------------------------------------------------------------------
def clean_label(value: Any) -> str | None:
    """A provider's account text as shown: control, format, surrogate and
    line / paragraph separator characters removed, trimmed, cut to 255
    UTF-16 code units; None when nothing is left or it is no text."""
    if not isinstance(value, str):
        return None
    kept = "".join(ch for ch in value
                   if unicodedata.category(ch) not in _REMOVED_CATEGORIES).strip()
    kept = cut_utf16(kept, LABEL_MAX_UNITS).strip()
    return kept or None


async def store_account_label(session: AsyncSession, principal: str, server_key: str,
                              label: str | None) -> None:
    """Write the label of the caller's token row (no row: nothing)."""
    await session.execute(
        update(McpOAuthToken)
        .where(McpOAuthToken.user_id == principal, McpOAuthToken.server_key == server_key)
        .values(account_label=clean_label(label)))
    await session.commit()


def _profile_request(server_key: str) -> tuple[str, dict[str, str], tuple[str, ...]] | None:
    if server_key.startswith(MICROSOFT_PREFIX):
        return GRAPH_ME, GRAPH_ME_PARAMS, ("mail", "userPrincipalName")
    if server_key.startswith(GOOGLE_PREFIX):
        return GMAIL_PROFILE, {}, ("emailAddress",)
    return None


async def _read_label(url: str, params: dict[str, str], fields: tuple[str, ...],
                      token: McpOAuthToken) -> str | None:
    headers = {"Authorization": f"{token.token_type or 'Bearer'} {token.access_token}",
               "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=LABEL_TIMEOUT_SECONDS, follow_redirects=False,
                                 trust_env=False, transport=HTTP_TRANSPORT) as client:
        async with client.stream("GET", url, params=params, headers=headers) as resp:
            if resp.status_code != 200:
                logger.info("connector sign-in: the account could not be read (status %s)",
                            resp.status_code)
                return None
            body = b""
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > LABEL_MAX_BYTES:
                    logger.info("connector sign-in: the account answer is too large")
                    return None
    try:
        answer = json.loads(body)
    except ValueError:
        logger.info("connector sign-in: the account answer is not JSON")
        return None
    if not isinstance(answer, dict):
        return None
    for field in fields:
        label = clean_label(answer.get(field))
        if label:
            return label
    return None


async def record_account_label(principal: str, server_key: str) -> None:
    """Read and store "Connected as ..." for the caller's new token of a
    ``connector:`` key; ``principal`` is the token's owner, the raw principal
    ``/oauth/callback`` checked (:func:`token_owner`). Never raises; a failure
    stores no label."""
    request = _profile_request(server_key)
    if request is None or not principal:
        return
    label: str | None = None
    try:
        async with SessionLocal() as session:
            tokens = await get_user_tokens(session, principal, [server_key])
        token = tokens.get(server_key)
        if token is None:
            return
        label = await _read_label(*request, token)
    except Exception as exc:  # noqa: BLE001 - best effort, the class only
        logger.info("connector sign-in: the account could not be read (%s)",
                    type(exc).__name__)
        label = None
    try:
        async with SessionLocal() as session:
            await store_account_label(session, principal, server_key, label)
    except Exception as exc:  # noqa: BLE001
        logger.warning("connector sign-in: the account label was not stored (%s)",
                       type(exc).__name__)


__all__ = [
    "CONNECTOR_PREFIX", "DISCONNECTED_OUTCOME", "SWITCH_ENV", "UNAVAILABLE", "authorize_url",
    "clean_label", "connector_part", "connectors_enabled", "disconnect", "lacks_consent",
    "mcp_spec_for_url", "record_account_label", "spec_for_key", "status_for",
    "store_account_label", "token_owner", "user_item", "user_items", "visible_entry",
]
