"""OAuth2 authorization-code callback for per-user MCP auth (auth_mode="oauth2").

The target authorization server redirects the user's browser here after they
sign in. We exchange the code for tokens (PKCE) and persist them per user, then
show a small page telling the user to return to the chat.

This route is served from the app root (mounted in ``app.py`` before the chat
catch-all). On Cloud Foundry it is reached through the approuter, so the
``JWTBindingMiddleware`` has already bound the calling user's identity.
"""

from __future__ import annotations

import html
import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from agents.auth import current_base_url, current_principal
from agents.connectors import signin
from agents.oauth2 import begin_authorization_for_agent, complete_authorization

logger = logging.getLogger(__name__)

router = APIRouter(tags=["oauth"])


def _page(title: str, body: str, *, ok: bool, auto_close: bool = False) -> HTMLResponse:
    # Both strings can carry attacker-influenced text (error_description from
    # the authorization server, the agent name from the query string, token
    # endpoint responses via ValueError), and this page is served on the
    # approuter origin with the session cookie. Escape before interpolating.
    title = html.escape(title, quote=True)
    body = html.escape(body, quote=True)
    color = "#2e7d32" if ok else "#c62828"
    # When opened as a popup from the chat, close shortly after success — the
    # chat detects the new token and continues on its own.
    close_script = (
        "<script>if(window.opener&&!window.opener.closed){"
        "setTimeout(function(){try{window.close();}catch(e){}},1500);}</script>"
        if auto_close
        else ""
    )
    markup = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background:#f4f5f7; color:#1d2129; display:flex; min-height:100vh; margin:0;
         align-items:center; justify-content:center; }}
  .card {{ background:#fff; border:1px solid #d9dce1; border-radius:8px; padding:32px 36px;
          max-width:440px; text-align:center; box-shadow:0 1px 4px rgba(0,0,0,.06); }}
  h1 {{ font-size:18px; margin:0 0 10px; color:{color}; }}
  p {{ color:#4b5563; line-height:1.5; margin:0 0 18px; }}
  a {{ display:inline-block; background:#0070f3; color:#fff; text-decoration:none;
      padding:9px 18px; border-radius:5px; font-weight:500; font-size:14px; }}
</style></head>
<body><div class="card"><h1>{title}</h1><p>{body}</p>
<a href="/">Return to chat</a></div>{close_script}</body></html>"""
    return HTMLResponse(markup, status_code=200 if ok else 400)


@router.get("/oauth/login")
async def oauth_login(request: Request, agent: str, server: str | None = None):
    """Start the OAuth2 authorization flow for an agent and redirect the user
    to the target's sign-in page. Linked from the chat when a specialist needs
    authorization, so the long authorize URL never has to survive the chat.

    ``server`` pins the flow to a specific MCP server (its normalized URL) so an
    agent with several oauth2 servers authorizes the one that needs sign-in."""
    user_id = current_principal.get()
    base_url = current_base_url.get()
    if not user_id or not base_url:
        return _page(
            "Cannot sign in",
            "Open the app through its approuter URL and try again.",
            ok=False,
        )
    try:
        url = await begin_authorization_for_agent(
            agent, user_id=user_id, base_url=base_url, server_key=server
        )
    except Exception:  # noqa: BLE001
        logger.exception("Failed to start authorization for %s", agent)
        url = None
    if not url:
        return _page(
            "Cannot sign in",
            f"No OAuth2 sign-in is configured for '{agent}'.",
            ok=False,
        )
    return RedirectResponse(url, status_code=302)


@router.get("/oauth/callback")
async def oauth_callback(request: Request) -> HTMLResponse:
    params = request.query_params
    error = params.get("error")
    if error:
        desc = params.get("error_description") or error
        return _page("Authorization failed", desc, ok=False)

    code = params.get("code")
    state = params.get("state")
    if not code or not state:
        return _page(
            "Authorization failed",
            "The authorization response was missing required parameters.",
            ok=False,
        )

    principal = current_principal.get()
    try:
        server_key = await complete_authorization(
            code=code, state=state, principal=principal
        )
    except ValueError as e:
        return _page("Authorization failed", str(e), ok=False)
    except Exception:  # noqa: BLE001
        logger.exception("OAuth callback failed")
        return _page(
            "Authorization failed",
            "An unexpected error occurred while completing sign-in. Please retry.",
            ok=False,
        )

    # "Connected as ..." of a connector sign-in: best effort, never fails the page.
    try:
        await signin.record_account_label(principal or "", server_key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("OAuth callback: the account label was not recorded (%s)",
                       type(exc).__name__)

    return _page(
        "You're signed in",
        "Authorization complete — you can close this window. The chat will "
        "continue automatically.",
        ok=True,
        auto_close=True,
    )
