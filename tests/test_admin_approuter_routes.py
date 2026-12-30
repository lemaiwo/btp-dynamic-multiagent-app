"""The approuter routes of the SAPUI5 admin at ``/admin/`` and ``/ui5admin/``.

The classic admin page is gone: the backend answers ``GET /admin`` with a
redirect to ``/admin/`` and serves nothing else under ``/admin/`` but its
admin API (``/admin/api/...``) and a fixed hint page at ``/admin/``. Behind the
approuter, ``/admin/`` is the SAPUI5 admin from the HTML5 Application
Repository (app ``comagentadmin``), exactly as ``/ui5admin/`` (kept for
bookmarks).

The first-match walk below uses Python's ``re.match`` as a stand-in for the
approuter's matcher, against the URL with its query string (the approuter
matches ``source`` against the URL WITH the query). It is not a run of the
approuter itself.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APPROUTER = ROOT / "approuter" / "xs-app.json"
UI5_ADMIN = ROOT / "ui5-admin" / "xs-app.json"

ADMIN = "$XSAPPNAME.admin"
USER = "$XSAPPNAME.user"
BACKEND = "pydantic-agent-backend"
REPO = "html5-apps-repo-rt"
CACHE = "no-cache, must-revalidate"

# The whole route of every admin entry of the approuter, in file order.
ADMIN_ROUTES = [
    {
        "source": "^/admin/api/(.*)$",
        "target": "/admin/api/$1",
        "destination": BACKEND,
        "authenticationType": "xsuaa",
        "csrfProtection": False,
        "scope": ADMIN,
    },
    {
        "source": "^/admin/resources/(.*)$",
        "target": "/1.120.50/resources/$1",
        "destination": "ui5",
        "authenticationType": "none",
        "csrfProtection": False,
    },
    {
        "source": "^/admin/backend/(.*)$",
        "target": "/admin/api/$1",
        "destination": BACKEND,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "csrfProtection": False,
    },
    {
        "source": "^/admin(\\?.*)?$",
        "target": "/admin$1",
        "destination": BACKEND,
        "authenticationType": "xsuaa",
        "csrfProtection": False,
        "scope": ADMIN,
    },
    {
        "source": "^/admin/(\\?.*)?$",
        "target": "/comagentadmin/index.html",
        "service": REPO,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "cacheControl": CACHE,
        "csrfProtection": False,
    },
    {
        "source": "^/admin/(.*)$",
        "target": "/comagentadmin/$1",
        "service": REPO,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "cacheControl": CACHE,
        "csrfProtection": False,
    },
    {
        "source": "^/ui5admin/resources/(.*)$",
        "target": "/1.120.50/resources/$1",
        "destination": "ui5",
        "authenticationType": "none",
        "csrfProtection": False,
    },
    {
        "source": "^/ui5admin/backend/(.*)$",
        "target": "/admin/api/$1",
        "destination": BACKEND,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "csrfProtection": False,
    },
    {
        "source": "^/ui5admin/?$",
        "target": "/comagentadmin/index.html",
        "service": REPO,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "cacheControl": CACHE,
        "csrfProtection": False,
    },
    {
        "source": "^/ui5admin/(.*)$",
        "target": "/comagentadmin/$1",
        "service": REPO,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "cacheControl": CACHE,
        "csrfProtection": False,
    },
]

# The app's own descriptor in the HTML5 repo: unchanged by serving the app at
# a second address.
UI5_ADMIN_ROUTES = [
    {
        "source": "^/backend/(.*)$",
        "target": "/admin/api/$1",
        "destination": BACKEND,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "csrfProtection": False,
    },
    {
        "source": "^/resources/(.*)$",
        "target": "/1.120.50/resources/$1",
        "destination": "ui5",
        "authenticationType": "none",
    },
    {
        "source": "^(.*)$",
        "target": "$1",
        "service": REPO,
        "authenticationType": "xsuaa",
        "scope": ADMIN,
        "_comment": (
            "Component-preload.js and manifest.json keep the same names on every "
            "deploy, and the repo sends no Cache-Control of its own -- so browsers "
            "fall back to heuristic caching and a returning admin boots a build "
            "that can be weeks old. no-cache asks for revalidation rather than "
            "forbidding storage: with the repo's ETag an unchanged file still "
            "answers 304, so this costs a conditional request, not a re-download."
        ),
        "cacheControl": CACHE,
    },
]


def _routes(path: Path = APPROUTER) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["routes"]


def _is_admin_source(source: str) -> bool:
    return source.startswith(("^/admin", "^/ui5admin"))


def resolve(url: str, routes: list[dict] | None = None) -> tuple[dict, str]:
    """The first route whose ``source`` matches ``url`` and its target.

    ``$1`` (and any ``$n``) of the target is filled with the match's group;
    a route without a target keeps the URL as it is.
    """
    for route in routes if routes is not None else _routes():
        m = re.match(route["source"], url)
        if m is None:
            continue
        target = route.get("target")
        if target is None:
            return route, url
        resolved = re.sub(
            r"\$(\d)", lambda g: m.group(int(g.group(1))) or "", target)
        return route, resolved
    raise AssertionError(f"no route matches {url!r}")


def test_admin_routes_snapshot_in_order_before_the_catch_all():
    routes = _routes()
    admin = [r for r in routes if _is_admin_source(r["source"])]
    assert admin == ADMIN_ROUTES
    sources = [r["source"] for r in routes]
    positions = [sources.index(r["source"]) for r in ADMIN_ROUTES]
    assert positions == sorted(positions)
    assert positions[-1] < sources.index("^(.*)$")
    # The /admin routes come first of all, as the one admin route did.
    assert sources[: 6] == [r["source"] for r in ADMIN_ROUTES[:6]]


def _check(url, *, kind, name, auth, scope, target):
    route, resolved = resolve(url)
    assert route.get(kind) == name, (url, route)
    other = "service" if kind == "destination" else "destination"
    assert other not in route, (url, route)
    assert route["authenticationType"] == auth, (url, route)
    assert route.get("scope") == scope, (url, route)
    assert resolved == target, (url, resolved)


@pytest.mark.parametrize("url, target", [
    ("/admin/api/agents", "/admin/api/agents"),
    ("/admin/api/runs?limit=5", "/admin/api/runs?limit=5"),
    ("/admin/backend/agents?x=1", "/admin/api/agents?x=1"),
    ("/admin", "/admin"),
    ("/admin?x=1", "/admin?x=1"),
    ("/ui5admin/backend/agents?x=1", "/admin/api/agents?x=1"),
])
def test_backend_urls(url, target):
    _check(url, kind="destination", name=BACKEND, auth="xsuaa",
           scope=ADMIN, target=target)


@pytest.mark.parametrize("url, target", [
    ("/admin/resources/sap-ui-core.js", "/1.120.50/resources/sap-ui-core.js"),
    ("/ui5admin/resources/sap-ui-core.js",
     "/1.120.50/resources/sap-ui-core.js"),
])
def test_ui5_resources(url, target):
    _check(url, kind="destination", name="ui5", auth="none", scope=None,
           target=target)


@pytest.mark.parametrize("url, target", [
    ("/admin/", "/comagentadmin/index.html"),
    ("/admin/?x=1", "/comagentadmin/index.html"),
    ("/admin/Component-preload.js", "/comagentadmin/Component-preload.js"),
    ("/admin/index.html", "/comagentadmin/index.html"),
    ("/admin/i18n/i18n.properties", "/comagentadmin/i18n/i18n.properties"),
    ("/ui5admin", "/comagentadmin/index.html"),
    ("/ui5admin/", "/comagentadmin/index.html"),
    ("/ui5admin/Component-preload.js", "/comagentadmin/Component-preload.js"),
    ("/ui5admin/index.html", "/comagentadmin/index.html"),
    ("/ui5admin/i18n/i18n.properties",
     "/comagentadmin/i18n/i18n.properties"),
])
def test_html5_repo_urls(url, target):
    _check(url, kind="service", name=REPO, auth="xsuaa", scope=ADMIN,
           target=target)


@pytest.mark.parametrize("url, target", [
    # Without the trailing slash these are no API, backend or resources
    # prefix: the HTML5 repository route answers them, behind the admin scope.
    ("/admin/api", "/comagentadmin/api"),
    ("/admin/backend", "/comagentadmin/backend"),
    ("/admin/resources", "/comagentadmin/resources"),
    # A query that holds the resources prefix does not make the request
    # unauthenticated: the source is matched from the start of the path.
    ("/admin/x?a=/admin/resources/", "/comagentadmin/x?a=/admin/resources/"),
])
def test_near_misses_stay_on_the_admin_scoped_html5_route(url, target):
    route, _ = resolve(url)
    assert route["source"] == "^/admin/(.*)$", (url, route)
    assert route.get("destination") != BACKEND, (url, route)
    _check(url, kind="service", name=REPO, auth="xsuaa", scope=ADMIN,
           target=target)


def test_a_dot_segment_after_resources_goes_to_ui5_never_the_backend():
    # The walk sees the raw text: ``..`` is not resolved, so the request is
    # handed to the ``ui5`` destination under its resources path, and never
    # reaches the backend's admin API without authentication.
    url = "/admin/resources/../api/x"
    route, _ = resolve(url)
    assert route["source"] == "^/admin/resources/(.*)$", route
    assert route.get("destination") != BACKEND, route
    _check(url, kind="destination", name="ui5", auth="none", scope=None,
           target="/1.120.50/resources/../api/x")


@pytest.mark.parametrize("url", ["/administrator", "/adminx", "/adminx?y=1"])
def test_look_alikes_fall_to_the_catch_all(url):
    route, resolved = resolve(url)
    assert route["source"] == "^(.*)$", (url, route)
    assert route["scope"] == USER
    assert resolved == url


def test_every_admin_route_needs_the_admin_scope_or_is_the_ui5_resources():
    routes = [r for r in _routes() if _is_admin_source(r["source"])]
    assert routes
    for r in routes:
        if r["source"].endswith("/resources/(.*)$"):
            assert r["destination"] == "ui5", r
            assert r["authenticationType"] == "none", r
            assert "service" not in r and "scope" not in r, r
            assert not r["target"].startswith(("/admin", "/inbox", "/ide")), r
        else:
            assert r["authenticationType"] == "xsuaa", r
            assert r.get("scope") == ADMIN, r


def test_the_apps_own_descriptor_is_unchanged():
    assert _routes(UI5_ADMIN) == UI5_ADMIN_ROUTES
