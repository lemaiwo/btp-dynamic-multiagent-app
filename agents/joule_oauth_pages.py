"""The HTML of the Joule MCP OAuth facade (``agents/joule_oauth.py``): the
approval page and the fixed refusal pages. No script, no external asset;
every value is HTML-escaped. The CSP has no ``form-action``: in Chromium and
WebKit that directive also blocks the redirect to XSUAA that follows the
Approve form.
"""
from __future__ import annotations

import html

from fastapi.responses import HTMLResponse

PAGE_HEADERS = {
    "Cache-Control": "no-store", "Pragma": "no-cache",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                               "style-src 'unsafe-inline'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

def page(status: int, title: str, text: str) -> HTMLResponse:
    body = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title></head><body style=\"font-family:sans-serif;"
        f"max-width:40rem;margin:3rem auto;padding:0 1rem\"><h1>{html.escape(title)}</h1>"
        f"<p>{html.escape(text)}</p></body></html>"
    )
    return HTMLResponse(body, status_code=status, headers=dict(PAGE_HEADERS))


def sign_in_failed(text: str = "This sign-in request is not valid. Start the sign-in "
                    "again from your application.", status: int = 400) -> HTMLResponse:
    return page(status, "Sign-in failed", text)



def consent_page(origin: str, action: str, client_name: str, redirect_uri: str,
                 fields: dict[str, str]) -> str:
    e = html.escape
    name = e(client_name) if client_name else "<em>no name given</em>"
    inputs = "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">'
                     for k, v in sorted(fields.items()))
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Approve access</title><style>body{font-family:sans-serif;max-width:42rem;"
        "margin:3rem auto;padding:0 1rem;line-height:1.5}code{word-break:break-all}"
        ".actions{display:flex;gap:1rem;margin-top:1.5rem}button{padding:.5rem 1.25rem;"
        "font-size:1rem}</style></head><body>"
        "<h1>Approve access</h1>"
        f"<p>An application asks to sign you in to <strong>{e(origin)}</strong>.</p>"
        f"<h2>Application name (unverified)</h2><p>{name}</p>"
        "<p>The application chose this name itself; it is not checked.</p>"
        f"<h2>Return address</h2><p><code>{e(redirect_uri)}</code></p>"
        "<p>After you approve, your sign-in goes to this address. Approve only if you "
        "started this sign-in and you recognise the address.</p>"
        "<h2>Permission</h2><p>Ask the agents made available to this client, as you.</p>"
        f"<form method=\"post\" action=\"{e(action)}\">{inputs}"
        "<div class=\"actions\"><button type=\"submit\" name=\"consent_action\" "
        "value=\"deny\">Deny</button><button type=\"submit\" name=\"consent_action\" "
        "value=\"approve\">Approve</button></div></form></body></html>"
    )
