"""Smoke test of the dashboards part of the web chat fake server (TEST-ONLY).

The fake (``tests/e2e/webchat_fake_server.py`` + ``webchat_fake_dashboards.py``)
is a standard-library ``http.server``, not an ASGI app, so the test serves the
real fake ``Handler`` on a free port in a thread and calls it over HTTP: the
wiring (``/me``, the ``/my/dashboards`` routing, the chat file store) is
exercised too. Every dashboard is neutral demo data.
"""
# ruff: noqa: E501
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

E2E = Path(__file__).resolve().parent / "e2e"
sys.path.insert(0, str(E2E))

import webchat_fake_server as fake  # noqa: E402
from webchat_fake_dashboards import DashboardFake  # noqa: E402

H = {"X-Requested-With": "XMLHttpRequest"}
BASE = "/chat/api/my/dashboards"
SUMMARY_KEYS = {"id", "title", "description", "agent", "refresh_mode", "refreshing", "last_refreshed_at",
                "last_refresh_status", "last_refresh_error", "updated_at"}
DASHBOARD_KEYS = SUMMARY_KEYS | {"access", "refresh_prompt", "layout", "revision", "stale_after_minutes", "stale",
                                 "created_at", "snapshot"}
V2_TYPES = {"kpi", "table", "bar", "line", "area", "pie", "scatter", "list", "agenda", "text"}


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), fake.Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def client(server):
    fake.DASHBOARDS = DashboardFake(store=fake.STORE, admin_agents=fake.ADMIN_AGENTS, developer=lambda: fake.DEVELOPER)
    with httpx.Client(base_url=server, headers=H, timeout=10) as c:
        yield c


def dashboard_file_id() -> str:
    return next(f["id"] for f in fake.STORE.files.values() if f["media_type"] == fake.DASHBOARD_TYPE)


def create(c: httpx.Client, **over) -> httpx.Response:
    body = {"file_id": dashboard_file_id(), "agent_ref": "admin:entitlement-analyst",
            "refresh_prompt": "Make a dashboard of our BTP spend from the entitlement export."} | over
    return c.post(f"{BASE}/from-file", json=body)


def test_the_page_is_at_the_root_and_chat_redirects(client):
    """As the real app: the web chat page at /, /chat a relative 307 to it."""
    page = client.get("/")
    assert page.status_code == 200 and 'id="app"' in page.text
    assert "Classic chat" not in page.text
    for path in ("/chat", "/chat/", "/chat?x=https://evil.example"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "/"
        assert "evil" not in r.text


def test_me_and_list(client):
    assert client.get("/chat/api/me").json()["dashboards"] is True
    rows = client.get(BASE).json()
    assert [r["title"] for r in rows] == ["Team workload"]
    assert set(rows[0]) == SUMMARY_KEYS
    assert rows[0]["agent"] == {"ref": "admin:entitlement-analyst", "name": "entitlement-analyst", "usable": True}


def test_get_seeded_uses_every_widget_type(client):
    did = client.get(BASE).json()[0]["id"]
    d = client.get(f"{BASE}/{did}").json()
    assert set(d) == DASHBOARD_KEYS
    widgets = d["layout"]["widgets"]
    assert {w["type"] for w in widgets} == V2_TYPES
    assert d["layout"]["version"] == 2 and 1 <= len(widgets) <= 12
    assert any(w["hidden"] for w in widgets)
    assert d["snapshot"]["data"]["people"] and d["snapshot"]["id"]
    for path in (f"{BASE}/00000000-0000-4000-8000-000000000000", f"{BASE}/not-an-id"):
        r = client.get(path)
        assert (r.status_code, r.json()) == (404, {"detail": "No such dashboard"})


def test_agents_the_caller_may_pick(client):
    rows = client.get(f"{BASE}/agents").json()
    refs = [r["ref"] for r in rows]
    assert "admin:entitlement-analyst" in refs
    assert "admin:btp-admin" not in refs  # it can write
    assert all(set(r) == {"ref", "name", "kind", "tier"} for r in rows)
    kinds = [r["kind"] for r in rows]
    assert kinds == sorted(kinds)  # admin agents first, then personal ones
    assert not any(r["name"] == "Quota watcher" for r in rows)  # it consults btp-admin


def test_from_file_converts_the_chat_dashboard(client):
    r = create(client)
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["title"] == "BTP spend, dev landscape"
    assert [w["id"] for w in d["layout"]["widgets"]] == [f"w{i}" for i in range(7)]
    assert [w["type"] for w in d["layout"]["widgets"]] == ["kpi", "kpi", "bar", "area", "pie", "scatter", "table"]
    kpi, bar, table = d["layout"]["widgets"][0], d["layout"]["widgets"][2], d["layout"]["widgets"][6]
    assert kpi["value"] == "w0.value" and kpi["trend"] == "w0.trend"
    assert bar["items"] == "w2" and bar["x"] == "c0" and [y["path"] for y in bar["y"]] == ["c1", "c2", "c3"]
    assert [c["format"] for c in table["columns"]] == ["text", "text", "text", "number"]
    data = d["snapshot"]["data"]
    assert data["w0"]["value"] == 2637 and data["w6"][0] == {"c0": "acme-core-dev", "c1": "hana-cloud", "c2": "hana", "c3": 980}
    assert d["revision"] == 1 and d["refresh_mode"] == "manual" and d["stale_after_minutes"] == 60


def test_from_file_refusals_in_order(client):
    r = client.post(f"{BASE}/from-file", content=b"{" + b" " * (64 * 1024) + b"}")
    assert (r.status_code, r.json()["detail"]) == (413, "The request body is larger than 64 KB")
    r = create(client, extra=1)
    assert r.status_code == 422 and r.json()["detail"][0]["type"] == "extra_forbidden"
    r = create(client, file_id="00000000-0000-4000-8000-000000000000", agent_ref="admin:nobody")
    assert (r.status_code, r.json()["detail"]) == (404, "No such file")
    xlsx = next(f["id"] for f in fake.STORE.files.values() if f["name"].endswith(".xlsx"))
    r = create(client, file_id=xlsx, agent_ref="admin:nobody")
    assert (r.status_code, r.json()["detail"]) == (422, "The file is not a dashboard")
    r = create(client, title=" ", agent_ref="admin:nobody")
    assert r.json()["detail"] == "title: must be 1 to 120 characters on one line"
    r = create(client, refresh_prompt="a\x00b", agent_ref="admin:nobody")
    assert r.json()["detail"] == "refresh_prompt: control characters other than line feed and tab are not allowed"
    r = create(client, stale_after_minutes=4, agent_ref="admin:nobody")
    assert r.json()["detail"] == "stale_after_minutes: must be a whole number from 5 to 10,080"
    r = create(client, agent_ref="admin:nobody")
    assert (r.status_code, r.json()["detail"]) == (422, "Unknown agent")
    r = create(client, agent_ref="admin:btp-admin")
    assert r.json()["detail"] == "This agent cannot refresh dashboards: it can write, send or approve"


def test_patch_conflict_and_reorder(client):
    d = create(client).json()
    stale = "2020-01-01T00:00:00+00:00"
    r = client.patch(f"{BASE}/{d['id']}", json={"expected_updated_at": stale, "title": "New"})
    assert (r.status_code, r.json()["detail"]) == (409, "The dashboard was changed meanwhile: reload it")
    ids = [w["id"] for w in d["layout"]["widgets"]]
    r = client.patch(f"{BASE}/{d['id']}", json={"expected_updated_at": d["updated_at"], "widgets": [{"id": ids[0], "hidden": False}]})
    assert (r.status_code, r.json()["detail"]) == (422, "widgets: must list every widget once")
    order = [{"id": i, "hidden": i == "w1"} for i in reversed(ids)]
    r = client.patch(f"{BASE}/{d['id']}", json={"expected_updated_at": d["updated_at"], "widgets": order, "title": "Spend"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["revision"] == 2 and out["title"] == "Spend"
    assert [w["id"] for w in out["layout"]["widgets"]] == list(reversed(ids))
    assert [w["id"] for w in out["layout"]["widgets"] if w["hidden"]] == ["w1"]


def test_refresh_runs_three_polls_then_ok(client):
    did = client.get(BASE).json()[0]["id"]
    before = client.get(f"{BASE}/{did}").json()["snapshot"]["id"]
    r = client.post(f"{BASE}/{did}/refresh")
    assert (r.status_code, r.json()) == (202, {"refreshing": True})
    r = client.post(f"{BASE}/{did}/refresh")
    assert (r.status_code, r.json()["detail"]) == (409, "A refresh is already running")
    for _ in range(3):
        assert client.get(f"{BASE}/{did}/status").json()["refreshing"] is True
    s = client.get(f"{BASE}/{did}/status").json()
    assert s["refreshing"] is False and s["last_refresh_status"] == "ok" and s["last_refresh_error"] is None
    assert s["snapshot_id"] != before
    assert client.get(f"{BASE}/{did}").json()["snapshot"]["id"] == s["snapshot_id"]


def test_refresh_fails_with_the_prompted_code(client):
    d = create(client, refresh_prompt="fail:timeout Show the spend.").json()
    assert client.post(f"{BASE}/{d['id']}/refresh").status_code == 202
    for _ in range(4):
        s = client.get(f"{BASE}/{d['id']}/status").json()
    assert (s["refreshing"], s["last_refresh_status"], s["last_refresh_error"]) == (False, "failed", "timeout")
    assert s["snapshot_id"] == d["snapshot"]["id"]


def test_too_many_refreshes_and_delete(client):
    a, b, c = (create(client).json()["id"] for _ in range(3))
    assert client.post(f"{BASE}/{a}/refresh").status_code == 202
    assert client.post(f"{BASE}/{b}/refresh").status_code == 202
    r = client.post(f"{BASE}/{c}/refresh")
    assert (r.status_code, r.json()["detail"]) == (429, "Too many refreshes are running: try again in a moment")
    assert client.delete(f"{BASE}/{a}").status_code == 204
    assert client.get(f"{BASE}/{a}").status_code == 404
    assert client.post(f"{BASE}/{c}/refresh").status_code == 202


def test_switched_off(client):
    fake.DASHBOARDS = DashboardFake(store=fake.STORE, admin_agents=fake.ADMIN_AGENTS,
                                    developer=lambda: fake.DEVELOPER, on=False)
    assert client.get("/chat/api/me").json()["dashboards"] is False
    r = client.get(BASE)
    assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})


def test_help_lists_the_flag():
    out = subprocess.run([sys.executable, str(E2E / "webchat_fake_server.py"), "--help"],
                         capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONUTF8": "1"})
    assert out.returncode == 0 and "--no-dashboards" in out.stdout


def test_seed_is_json_safe():
    json.dumps(DashboardFake(store=fake.STORE, admin_agents=fake.ADMIN_AGENTS, developer=lambda: True).listing())


# ---- aligned with the real routes (Task 12) ----
def test_timestamps_are_iso_with_an_offset(client):
    d = create(client).json()
    stamps = [d["updated_at"], d["created_at"], d["snapshot"]["created_at"]]
    stamps += [r["updated_at"] for r in client.get(BASE).json()]
    assert all(s.endswith("+00:00") and not s.endswith("Z") for s in stamps), stamps


def test_refresh_prompt_length_before_control(client):
    r = create(client, refresh_prompt="\x01" + "a" * 4001, agent_ref="admin:nobody")
    assert (r.status_code, r.json()["detail"]) == (422, "refresh_prompt: must be 1 to 4,000 characters")
    d = create(client).json()
    r = client.patch(f"{BASE}/{d['id']}", json={"expected_updated_at": d["updated_at"], "refresh_prompt": "\x01" + "a" * 4001})
    assert (r.status_code, r.json()["detail"]) == (422, "refresh_prompt: must be 1 to 4,000 characters")


def test_from_file_too_many_columns(client):
    src = next(f for f in fake.STORE.files.values() if f["media_type"] == fake.DASHBOARD_TYPE)
    cols = [f"c{k}" for k in range(101)]
    table = {"type": "table", "title": "Wide", "data": {"columns": cols, "rows": [list(range(101))]}}
    wide = fake.STORE.add_file(src["conversation_id"], src["message_id"], "generated", "wide.dashboard.json", fake.DASHBOARD_TYPE,
                               json.dumps({"title": "Wide", "widgets": [table, dict(table, title="Wide 2")]}).encode())
    r = create(client, file_id=wide["id"], title=" ", agent_ref="admin:nobody")
    assert (r.status_code, r.json()["detail"]) == (422, "This dashboard has too many columns to be saved")
    narrow = fake.STORE.add_file(src["conversation_id"], src["message_id"], "generated", "narrow.dashboard.json", fake.DASHBOARD_TYPE,
                                 json.dumps({"title": "Narrow", "widgets": [table]}).encode())
    assert create(client, file_id=narrow["id"]).status_code == 201


def test_scripted_states_failed_and_unreadable(client):
    fake.DASHBOARDS = DashboardFake(store=fake.STORE, admin_agents=fake.ADMIN_AGENTS, developer=lambda: fake.DEVELOPER, states=True)
    rows = {r["title"]: r for r in client.get(BASE).json()}
    assert set(rows) == {"Team workload", "Failed refresh", "From a newer version"}
    failed = rows["Failed refresh"]
    assert (failed["last_refresh_status"], failed["last_refresh_error"]) == ("failed", "sign_in_needed")
    assert client.post(f"{BASE}/{failed['id']}/refresh").status_code == 202
    for _ in range(4):
        s = client.get(f"{BASE}/{failed['id']}/status").json()
    assert (s["refreshing"], s["last_refresh_status"], s["last_refresh_error"]) == (False, "failed", "sign_in_needed")
    newer = rows["From a newer version"]
    r = client.get(f"{BASE}/{newer['id']}")
    assert (r.status_code, r.json()["detail"]) == (422, "This dashboard cannot be shown in this version.")
    r = client.patch(f"{BASE}/{newer['id']}", json={"expected_updated_at": "2020-01-01T00:00:00+00:00", "title": "x"})
    assert (r.status_code, r.json()["detail"]) == (422, "This dashboard cannot be shown in this version.")
    r = client.patch(f"{BASE}/00000000-0000-4000-8000-000000000000", json={"expected_updated_at": "2020-01-01T00:00:00+00:00"})
    assert r.status_code == 404
    assert client.delete(f"{BASE}/{newer['id']}").status_code == 204


def test_scripted_states_from_the_environment(monkeypatch):
    monkeypatch.setenv("FAKE_DASHBOARD_STATES", "1")
    assert len(DashboardFake(store=fake.STORE, admin_agents=fake.ADMIN_AGENTS, developer=lambda: True).listing()) == 3
    monkeypatch.delenv("FAKE_DASHBOARD_STATES")
    assert len(DashboardFake(store=fake.STORE, admin_agents=fake.ADMIN_AGENTS, developer=lambda: True).listing()) == 1


def test_a_personal_agent_without_an_available_consult(client):
    """As agents/webchat/dashboard_rules.py: a personal agent needs at least one
    consult that is available (NO_CONSULT): not offered, 422 at save and PATCH."""
    rule = "This agent cannot refresh dashboards: it consults no agent that is available"
    lonely = fake.STORE.put_agent(None, {"name": "Lonely", "instructions": "x", "consults": []})
    ghost = fake.STORE.put_agent(None, {"name": "Ghost consult", "instructions": "x", "consults": ["no-such-agent"]})
    fine = fake.STORE.put_agent(None, {"name": "Analyst helper", "instructions": "x", "consults": ["entitlement-analyst", "no-such-agent"]})
    try:
        refs = [r["ref"] for r in client.get(f"{BASE}/agents").json()]
        assert f"mine:{lonely['id']}" not in refs and f"mine:{ghost['id']}" not in refs
        assert f"mine:{fine['id']}" in refs  # one available consult is enough
        for a in (lonely, ghost):
            r = create(client, agent_ref=f"mine:{a['id']}")
            assert (r.status_code, r.json()["detail"]) == (422, rule)
        did = create(client).json()
        r = client.patch(f"{BASE}/{did['id']}", json={"expected_updated_at": did["updated_at"], "agent_ref": f"mine:{lonely['id']}"})
        assert (r.status_code, r.json()["detail"]) == (422, rule)
    finally:
        for a in (lonely, ghost, fine):
            fake.STORE.my_agents.pop(a["id"], None)
