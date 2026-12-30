"""CSRF protection on the IDE backend routes (approuter + ui5-ide standalone)."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

IDE_ROUTES = {
    "approuter/xs-app.json": {"^/ui5ide/backend/(.*)$", "^/ide/api/(.*)$"},
    "ui5-ide/xs-app.json": {"^/backend/(.*)$"},
}

# (source, csrfProtection) of every other route, as of the IDE phase 1c commit
# (None = key absent).
BASELINE = {
    "approuter/xs-app.json": {
        # The admin: its API, and the SAPUI5 admin (ui5-admin/) at /admin/
        # as at /ui5admin/; /admin itself goes to the backend's redirect
        # (tests/test_admin_approuter_routes.py pins the whole routes).
        "^/admin/api/(.*)$": False,
        "^/admin/resources/(.*)$": False,
        "^/admin/backend/(.*)$": False,
        "^/admin(\\?.*)?$": False,
        "^/admin/(\\?.*)?$": False,
        "^/admin/(.*)$": False,
        "^/healthz$": False,
        "^/.well-known/(agent-card|agent).json$": False,
        "^/a2a$": False,
        # The invoke API: server-to-server, like /a2a (agents/invoke.py).
        "^/api/invoke/(.*)$": False,
        # The Joule Work MCP server, its anonymous RFC 9728 metadata and its
        # OAuth facade (agents/joule_oauth.py; the approval form has its own
        # cookie and signature binding).
        "^/mcp/agents(/)?(\\?.*)?$": False,
        "^/\\.well-known/oauth-protected-resource/mcp/agents(\\?.*)?$": False,
        "^/\\.well-known/oauth-authorization-server(\\?.*)?$": False,
        "^/mcp/oauth/register(\\?.*)?$": False,
        "^/mcp/oauth/authorize(\\?.*)?$": False,
        "^/mcp/oauth/token(\\?.*)?$": False,
        "^/mcp/oauth/callback(\\?.*)?$": False,
        "^/ui5admin/resources/(.*)$": False,
        "^/ui5admin/backend/(.*)$": False,
        "^/ui5admin/?$": False,
        "^/ui5admin/(.*)$": False,
        "^/ui5ide/resources/(.*)$": False,
        "^/ui5ide/?$": False,
        "^/ui5ide/(.*)$": False,
        # The SAPUI5 inbox (ui5-inbox/) and its backend route: csrf off like
        # /inbox/api; the app's Origin check covers /inbox/api.
        "^/ui5inbox/resources/(.*)$": False,
        "^/ui5inbox/backend/(.*)$": False,
        "^/ui5inbox(\\?.*)?$": False,
        "^/ui5inbox/(\\?.*)?$": False,
        "^/ui5inbox/(.*)$": False,
        # The inbox API (agents/inbox_routes.py) and the address /inbox, which
        # redirects to /ui5inbox/: csrf off like /chat.
        "^/inbox/api/(.*)$": False,
        "^/inbox/?(\\?.*)?$": False,
        "^(.*)$": False,
    },
    "ui5-ide/xs-app.json": {
        "^/resources/(.*)$": None,
        "^(.*)$": None,
    },
}


def _routes(rel):
    data = json.loads((ROOT / rel).read_text())
    return {r["source"]: r.get("csrfProtection") for r in data["routes"]}


def test_ide_backend_routes_have_csrf_protection():
    for rel, sources in IDE_ROUTES.items():
        routes = _routes(rel)
        for s in sources:
            assert routes[s] is True, (rel, s)


def test_other_routes_unchanged():
    for rel, expected in BASELINE.items():
        routes = _routes(rel)
        others = {s: v for s, v in routes.items() if s not in IDE_ROUTES[rel]}
        assert others == expected, rel


# Review minor: the whole route of every IDE entry in the approuter, in order
# (the approuter takes the first match, so ``^/ui5ide/(.*)$`` must stay after
# the backend route). Any drift -- a scope, a destination, an auth type, a
# CSRF flag -- fails here and has to be made on purpose.
IDE_APPROUTER_ROUTES = [
    {
        "source": "^/ui5ide/resources/(.*)$",
        "target": "/1.120.50/resources/$1",
        "destination": "ui5",
        "authenticationType": "none",
        "csrfProtection": False,
    },
    {
        "source": "^/ui5ide/backend/(.*)$",
        "target": "/ide/api/$1",
        "destination": "pydantic-agent-backend",
        "authenticationType": "xsuaa",
        "scope": "$XSAPPNAME.developer",
        "csrfProtection": True,
    },
    {
        "source": "^/ide/api/(.*)$",
        "target": "/ide/api/$1",
        "destination": "pydantic-agent-backend",
        "authenticationType": "xsuaa",
        "scope": "$XSAPPNAME.developer",
        "csrfProtection": True,
    },
    {
        "source": "^/ui5ide/?$",
        "target": "/comagentide/index.html",
        "service": "html5-apps-repo-rt",
        "authenticationType": "xsuaa",
        "scope": "$XSAPPNAME.developer",
        "cacheControl": "no-cache, must-revalidate",
        "csrfProtection": False,
    },
    {
        "source": "^/ui5ide/(.*)$",
        "target": "/comagentide/$1",
        "service": "html5-apps-repo-rt",
        "authenticationType": "xsuaa",
        "scope": "$XSAPPNAME.developer",
        "cacheControl": "no-cache, must-revalidate",
        "csrfProtection": False,
    },
]


def test_ide_approuter_routes_snapshot():
    data = json.loads((ROOT / "approuter/xs-app.json").read_text())
    ide = [r for r in data["routes"]
           if r["source"].startswith(("^/ui5ide", "^/ide/"))]
    assert ide == IDE_APPROUTER_ROUTES
    # ... and they come before the catch-all, in this order.
    sources = [r["source"] for r in data["routes"]]
    positions = [sources.index(r["source"]) for r in IDE_APPROUTER_ROUTES]
    assert positions == sorted(positions)
    assert positions[-1] < sources.index("^(.*)$")
