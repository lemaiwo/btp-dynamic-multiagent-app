"""The two page routes left at ``/admin`` once the classic admin page went.

``GET /admin`` is a 307 to the relative ``/admin/``; ``GET /admin/`` is a fixed
hint page for someone who reaches the backend without the approuter (behind
the approuter ``/admin/`` is the SAPUI5 admin and never reaches the backend).
Both are behind ``require_admin``. The admin API under ``/admin/api`` did not
move.

Run:  .venv/Scripts/python -m pytest tests/test_admin_page_routes.py -q
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

import app as app_module  # noqa: E402
from agents import auth  # noqa: E402
from agents.db import init_db  # noqa: E402


class _StubValidator:
    def __init__(self, tokens):
        self.tokens = tokens

    def validate(self, token):
        if token not in self.tokens:
            raise HTTPException(status_code=401, detail="Invalid token")
        return self.tokens[token]

    def has_scope(self, payload, scope):
        return scope in payload.get("scope", [])


TOKENS = {
    "admin": {"user_name": "adam", "grant_type": "authorization_code", "scope": ["admin"]},
    "user": {"user_name": "uma", "grant_type": "authorization_code", "scope": ["user"]},
}


@pytest.fixture
async def client():
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app_module.app),
                           base_url="http://test") as c:
        yield c


@pytest.fixture
def validator(monkeypatch):
    v = _StubValidator(TOKENS)
    monkeypatch.setattr(auth, "get_validator", lambda: v)
    return v


def _bearer(token):
    return {"authorization": f"Bearer {token}"}


@pytest.mark.parametrize("url", ["/admin", "/admin?x=1", "/admin?next=https://evil.example"])
async def test_admin_redirects_to_the_relative_slash_path(client, url):
    r = await client.get(url, follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/admin/"


async def test_the_hint_page_is_fixed_html(client):
    r = await client.get("/admin/?q=marker-zz9-value", follow_redirects=False)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "no-store" in r.headers["cache-control"]
    body = r.text
    assert "<script" not in body.lower()
    assert "marker-zz9-value" not in body
    assert "Agent administration" in body
    assert "npm start" in body
    assert 'href="/"' in body


@pytest.mark.parametrize("url", ["/admin", "/admin/"])
async def test_both_routes_need_a_token(client, validator, url):
    r = await client.get(url, follow_redirects=False)
    assert r.status_code == 401


@pytest.mark.parametrize("url", ["/admin", "/admin/"])
async def test_both_routes_need_the_admin_scope(client, validator, url):
    r = await client.get(url, headers=_bearer("user"), follow_redirects=False)
    assert r.status_code == 403


async def test_an_admin_passes_both_routes(client, validator):
    r = await client.get("/admin", headers=_bearer("admin"), follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (307, "/admin/")
    r = await client.get("/admin/", headers=_bearer("admin"), follow_redirects=False)
    assert r.status_code == 200


async def test_the_admin_api_did_not_move(client):
    r = await client.get("/admin/api/agents", follow_redirects=False)
    assert r.status_code == 200
    assert isinstance(r.json(), list)


async def test_an_unknown_admin_path_is_404(client):
    r = await client.get("/admin/nope", follow_redirects=False)
    assert r.status_code == 404
    assert "location" not in r.headers
