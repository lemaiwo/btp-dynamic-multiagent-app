"""The user's connector routes: ``/chat/api/my/connectors`` (design 2026-12-23).

The router's own prefix is ``/my/connectors``; ``agents.webchat.routes``
includes it into its router (prefix ``/chat/api``, behind ``require_user``).
With ``CHAT_CONNECTORS`` exactly ``0`` every route is a 404 before anything
is read. A caller sees only entries the admin switched on whose audience
their role allows (advanced: ``access.is_developer``); any other entry is the
404 ``No such connector``, as is an unknown id. The signed-in identity is
``current_principal`` and the validated claims, never the body: enablements
and confirmations are keyed by ``webchat.store.caller()``, the sign-in and its
token by ``signin.token_owner()`` (the raw principal ``agents.oauth2`` uses).

- ``GET ""``: ``{limits: {enabled: 10}, connectors: [Item]}``
  (``signin.user_items``).
- ``PUT /{id}`` ``{enabled: <strict bool>}``: the updated Item; 409 past the
  limit (every enablement row counts). Removing always works for the user's
  own enablement, also of an entry no longer offered (listed ``unavailable``).
- ``GET /{id}/sign-in``: opened by the page in a popup; a 302 to the
  provider's authorize URL with a state bound to the caller, or the HTML
  page of ``agents/oauth_routes._page`` (400) with a fixed text. The
  provider returns to the existing ``/oauth/callback``.
- ``DELETE /{id}/sign-in``: ``{disconnected: [id]}`` (``signin.disconnect``).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, StrictBool

from agents.access import caller_is_developer
from agents.auth import current_base_url, current_claims
from agents.connectors import confirm_outcomes, signin
from agents.connectors import store as cs
from agents.db import SessionLocal
from agents.oauth_routes import _page
from agents.webchat import store
from agents.webchat.channels_store import signed_in

logger = logging.getLogger(__name__)

NOT_AVAILABLE = "This connector is not available."
ENABLE_FIRST = "Enable the connector first."
NO_SIGN_IN = "This connector needs no sign-in."
SIGNED_IN_REQUIRED = "A signed-in user is required."
NOT_STARTED = "The sign-in could not be started."
NO_BASE_URL = "Open the app through its approuter URL and try again."
NO_OWNER = "Your user id is too long to sign in to a connector."
PAGE_TITLE = "Cannot sign in"


async def _switched_on() -> None:
    if not signin.connectors_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/my/connectors", tags=["webchat"],
                   dependencies=[Depends(_switched_on)])


class EnabledIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=cs.NOT_FOUND)


@router.get("")
async def list_connectors() -> dict[str, Any]:
    async with SessionLocal() as db:
        items = await signin.user_items(db, store.caller(), advanced=caller_is_developer(),
                                        owner=signin.token_owner())
    return {"limits": {"enabled": cs.MAX_ENABLED}, "connectors": items}


@router.put("/{connector_id}")
async def set_enabled(connector_id: str, body: EnabledIn) -> dict[str, Any]:
    principal = store.caller()
    advanced = caller_is_developer()
    async with SessionLocal() as db:
        try:
            await cs.set_user_enabled(db, principal, connector_id, body.enabled,
                                      advanced=advanced, commit=False)
        except cs.ConnectorNotFound:
            raise _not_found() from None
        except cs.EnableLimit:
            raise HTTPException(status_code=409, detail=cs.ENABLE_LIMIT_TEXT) from None
        if not body.enabled:
            # Switched off (or an unavailable one removed): the caller's cards of
            # this entry can no longer be confirmed. Same transaction as the
            # removal; the sign-in itself stays (that is Disconnect).
            await confirm_outcomes.expire_pending(
                db, connector_ids=[connector_id], principal=principal,
                outcome=signin.DISCONNECTED_OUTCOME, commit=False)
        await db.commit()
    async with SessionLocal() as db:
        try:
            return await signin.user_item(db, principal, connector_id, advanced=advanced,
                                          owner=signin.token_owner(), unavailable_ok=True)
        except cs.ConnectorNotFound:
            raise _not_found() from None


def _refused(text: str) -> HTMLResponse:
    return _page(PAGE_TITLE, text, ok=False)


@router.get("/{connector_id}/sign-in", response_model=None)
async def sign_in(connector_id: str) -> HTMLResponse | RedirectResponse:
    if not signed_in(current_claims.get()):
        return _refused(SIGNED_IN_REQUIRED)
    owner = signin.token_owner()
    if owner is None:
        return _refused(NO_OWNER)
    principal = store.caller()
    async with SessionLocal() as db:
        row = await signin.visible_entry(db, connector_id, advanced=caller_is_developer())
        if row is None:
            return _refused(NOT_AVAILABLE)
        if row.id not in await cs.user_enabled_ids(db, principal):
            return _refused(ENABLE_FIRST)
    if not cs.sign_in_key_of(row):
        return _refused(NO_SIGN_IN)
    base_url = current_base_url.get()
    if not base_url:
        return _refused(NO_BASE_URL)
    try:
        url = await signin.authorize_url(row, owner=owner, base_url=base_url)
    except Exception as exc:  # noqa: BLE001 - the class only: texts may name endpoints
        logger.warning("connector %s: the sign-in could not be started (%s)",
                       row.slug, type(exc).__name__)
        url = None
    if not url:
        return _refused(NOT_STARTED)
    return RedirectResponse(url, status_code=302)


@router.delete("/{connector_id}/sign-in")
async def disconnect(connector_id: str) -> dict[str, Any]:
    async with SessionLocal() as db:
        try:
            ids = await signin.disconnect(db, store.caller(), connector_id,
                                          advanced=caller_is_developer(),
                                          owner=signin.token_owner())
        except cs.ConnectorNotFound:
            raise _not_found() from None
    return {"disconnected": ids}
