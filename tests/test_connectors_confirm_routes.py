"""Connector library, task 4: the confirmation routes
(``agents/connectors/confirm_routes.py``):
``GET``/``POST /chat/api/conversations/{cid}/confirmations/{id}``.

The refusals come in the contract's order: 403 for a caller who is not a
signed-in user (decision only), 404 (id form, another user or conversation,
a channel), 413, 422 (body), 409 (expired, decided, changed, no longer
sendable). The decision takes only ``{decision, digest}``: nothing in the
body can change what is sent.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_confirm_routes.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

from agents import auth  # noqa: E402
from agents.auth import current_jwt, current_principal  # noqa: E402
from agents.connectors import confirm_routes  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.db import ChatConfirmation, ChatConversation, SessionLocal  # noqa: E402
from agents.validation_errors import install_validation_handler  # noqa: E402
from tests.connectors_confirm_helpers import (  # noqa: E402
    ALICE,
    BOB,
    enable_for,
    fresh_db,
    install_fake,
    make_connector,
    make_conversation,
    make_message,
    send_args,
    wipe,
)

API = "/chat/api"


def bound_app() -> Any:
    inner = FastAPI()
    inner.include_router(confirm_routes.router)
    install_validation_handler(inner)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        headers = dict(scope["headers"])
        user = headers.get(b"x-test-user", ALICE.encode()).decode()
        p = current_principal.set(user)
        j = current_jwt.set(f"jwt-of-{user}")
        try:
            await inner(scope, receive, send)
        finally:
            current_principal.reset(p)
            current_jwt.reset(j)

    return asgi


@pytest.fixture(autouse=True)
async def clean(monkeypatch: Any) -> Any:
    saved = (auth._validator, auth._validator_checked)
    auth._validator, auth._validator_checked = None, True
    monkeypatch.delenv("CHAT_CONNECTORS", raising=False)
    await fresh_db()
    yield
    await cf.drain()
    await wipe()
    auth._validator, auth._validator_checked = saved


@pytest.fixture
async def client() -> Any:
    async with AsyncClient(transport=ASGITransport(app=bound_app()),
                           base_url="http://test") as c:
        yield c


@pytest.fixture
def fake(monkeypatch: Any) -> Any:
    return install_fake(monkeypatch)


@pytest.fixture
async def pending(fake: Any) -> dict[str, str]:
    row = await make_connector()
    await enable_for(ALICE, row.id)
    conv = await make_conversation(ALICE)
    msg = await make_message(conv)
    ctx = cf.ProposeContext(principal=ALICE, conversation_id=conv, message_id=msg,
                            emit=lambda _card: None)
    answer = await cf.propose(ctx, connector_id=row.id, action="mail_send", args=send_args())
    cid = answer["confirmation_id"]
    async with SessionLocal() as db:
        digest = (await db.execute(select(ChatConfirmation.digest)
                                   .where(ChatConfirmation.id == cid))).scalar_one()
    return {"conv": conv, "id": cid, "digest": digest}


def url(p: dict[str, str], cid: str | None = None, conv: str | None = None) -> str:
    return f"{API}/conversations/{conv or p['conv']}/confirmations/{cid or p['id']}"


async def test_get_answers_the_card(client: Any, pending: dict[str, str]) -> None:
    r = await client.get(url(pending))
    assert r.status_code == 200
    card = r.json()
    assert card["id"] == pending["id"] and card["status"] == "pending"
    assert card["digest"] == pending["digest"]
    assert card["title"] == "Send mail"
    assert card["action"] == "mail_send" and card["connector_type"] == "outlook_mail"
    assert card["connector"]["name"] == card["connector"]["name"].strip() != ""


@pytest.mark.parametrize("who,how", [("bob", "user"), ("alice", "conv"), ("alice", "badid")])
async def test_get_not_found(client: Any, pending: dict[str, str], who: str, how: str) -> None:
    other_conv = await make_conversation(ALICE)
    target = {"user": url(pending), "conv": url(pending, conv=other_conv),
              "badid": url(pending, cid="NOT-HEX")}[how]
    r = await client.get(target, headers={"x-test-user": BOB if who == "bob" else ALICE})
    assert r.status_code == 404
    assert r.json() == {"detail": cf.NOT_FOUND}


async def test_decide_confirm(client: Any, pending: dict[str, str], fake: Any) -> None:
    r = await client.post(url(pending), json={"decision": "confirm",
                                              "digest": pending["digest"]})
    assert r.status_code == 200
    answer = r.json()
    assert answer["status"] == "done" and answer["action"] == "mail_send"
    assert answer["connector_type"] == "outlook_mail"
    assert answer["outcome"] == {"code": "sent", "message": cf.OUTCOME_MESSAGES["sent"]}
    assert len(fake.calls) == 1


async def test_decide_decline(client: Any, pending: dict[str, str], fake: Any) -> None:
    r = await client.post(url(pending), json={"decision": "decline",
                                              "digest": pending["digest"]})
    assert r.status_code == 200 and r.json()["status"] == "declined"
    assert fake.calls == []


async def test_a_client_token_is_403(client: Any, pending: dict[str, str], fake: Any,
                                     monkeypatch: Any) -> None:
    monkeypatch.setattr(confirm_routes, "signed_in", lambda _claims: False)
    r = await client.post(url(pending), json={"decision": "confirm",
                                              "digest": pending["digest"]})
    assert r.status_code == 403
    assert r.json() == {"detail": confirm_routes.SIGNED_IN_REQUIRED}
    assert fake.calls == []


@pytest.mark.parametrize("how", ["user", "conv", "badid", "channel"])
async def test_decide_not_found_before_the_body(client: Any, pending: dict[str, str],
                                                fake: Any, how: str) -> None:
    headers = {"x-test-user": BOB} if how == "user" else {}
    target = url(pending)
    if how == "conv":
        target = url(pending, conv=await make_conversation(ALICE))
    elif how == "badid":
        target = url(pending, cid="x" * 37)
    elif how == "channel":
        async with SessionLocal() as db:
            await db.execute(update(ChatConversation)
                             .where(ChatConversation.id == pending["conv"])
                             .values(kind="channel"))
            await db.commit()
    # an oversized body would be 413: the 404 comes first
    r = await client.post(target, content=b"{" + b" " * 5000 + b"}", headers=headers)
    assert r.status_code == 404
    assert r.json() == {"detail": cf.NOT_FOUND}
    assert fake.calls == []


async def test_too_large(client: Any, pending: dict[str, str]) -> None:
    r = await client.post(url(pending), content=b"{" + b" " * 5000 + b"}")
    assert r.status_code == 413
    assert r.json() == {"detail": confirm_routes.TOO_LARGE}


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b'{"decision": "confirm"}', b'{"digest": "x"}',
    b'{"decision": "confirm", "digest": "x", "args": {"to": ["eve@example.com"]}}',
    b'{"decision": "confirm", "digest": 5}',
])
async def test_body_refused(client: Any, pending: dict[str, str], fake: Any,
                            body: bytes) -> None:
    r = await client.post(url(pending), content=body)
    assert r.status_code == 422
    assert r.json() == {"detail": confirm_routes.KEYS_REFUSED}
    assert fake.calls == []


@pytest.mark.parametrize("decision", ["approve", True, None, "CONFIRM"])
async def test_decision_refused(client: Any, pending: dict[str, str], decision: Any) -> None:
    r = await client.post(url(pending), content=json.dumps(
        {"decision": decision, "digest": pending["digest"]}).encode())
    assert r.status_code == 422
    assert r.json() == {"detail": confirm_routes.DECISION_REFUSED}


async def test_409s(client: Any, pending: dict[str, str], fake: Any) -> None:
    r = await client.post(url(pending), json={"decision": "confirm", "digest": "0" * 64})
    assert (r.status_code, r.json()) == (409, {"detail": cf.CHANGED_TEXT})
    ok = {"decision": "confirm", "digest": pending["digest"]}
    assert (await client.post(url(pending), json=ok)).status_code == 200
    r = await client.post(url(pending), json=ok)
    assert (r.status_code, r.json()) == (409, {"detail": cf.DECIDED_TEXT})
    assert len(fake.calls) == 1


async def test_switched_off(client: Any, pending: dict[str, str], monkeypatch: Any) -> None:
    monkeypatch.setenv("CHAT_CONNECTORS", "0")
    assert (await client.get(url(pending))).status_code == 404
    r = await client.post(url(pending), json={"decision": "confirm",
                                              "digest": pending["digest"]})
    assert r.status_code == 404


async def test_the_real_app_serves_the_routes(pending: dict[str, str]) -> None:
    import app as app_module

    saved = app_module.ON_CF
    app_module.ON_CF = False
    try:
        async with AsyncClient(transport=ASGITransport(app=app_module.app),
                               base_url="http://test") as c:
            # local: the app binds `local-dev`, whose request this is not
            r = await c.get(url(pending))
            assert (r.status_code, r.json()) == (404, {"detail": cf.NOT_FOUND})
    finally:
        app_module.ON_CF = saved
