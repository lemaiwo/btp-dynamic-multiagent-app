"""The redirect allow-list of the Joule MCP OAuth facade
(``agents/joule_oauth.py``): ``JOULE_MCP_REDIRECT_URIS``, deny by default.

Why it exists, and the entry forms, are in that module's docstring. Every
check here is positive recognition: a URI or entry of another form admits
nothing.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit

REDIRECT_ENV = "JOULE_MCP_REDIRECT_URIS"
MAX_URI = 512
SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")
# Never a native client's scheme (and http(s) only through the URL rules).
_DANGEROUS_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "about", "blob",
                                "http", "https", "ftp", "ws", "wss"})
_LOOPBACK_ENTRIES = {"http://localhost:*": "localhost", "http://127.0.0.1:*": "127.0.0.1"}


def clean_uri(uri: Any) -> Any:
    """``urlsplit(uri)`` of a redirect URI this facade would ever use, else
    ``None``: ASCII without space or control characters, at most
    ``MAX_URI``, no fragment, no userinfo, no backslash, no dot segment; an
    http(s) URI with a host; a custom scheme that is not a dangerous one."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI or not uri.isascii():
        return None
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in uri) or "#" in uri or "\\" in uri:
        return None
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return None
    if not SCHEME.fullmatch(parts.scheme) or "@" in parts.netloc:
        return None
    path = parts.path.lower()
    # An encoded "/" or "\" could become a separator (and "%2F.." a dot
    # segment) wherever the path is decoded later: refused outright.
    if "%2f" in path or "%5c" in path:
        return None
    segments = path.replace("%2e", ".").split("/")
    if any(s in (".", "..") for s in segments):
        return None
    if parts.scheme in ("http", "https"):
        return parts if parts.hostname else None
    return None if parts.scheme in _DANGEROUS_SCHEMES else parts


def _entries() -> list[str]:
    return [e.strip() for e in (os.environ.get(REDIRECT_ENV) or "").split(",") if e.strip()]


def _matches(entry: str, uri: str, parts: Any) -> bool:
    if entry in _LOOPBACK_ENTRIES:
        return parts.scheme == "http" and parts.hostname == _LOOPBACK_ENTRIES[entry]
    if not entry.endswith("*"):
        if entry != uri:
            return False
        if parts.scheme == "http":
            return False
        return clean_uri(entry) is not None
    stem = entry[:-1]
    if stem.endswith(":") and SCHEME.fullmatch(stem[:-1]):
        scheme = stem[:-1]
        return scheme not in _DANGEROUS_SCHEMES and parts.scheme == scheme
    entry_parts = clean_uri(stem)
    if entry_parts is None or entry_parts.scheme != "https" or entry_parts.query:
        return False
    return (parts.scheme == "https" and parts.hostname == entry_parts.hostname
            and parts.port == entry_parts.port and parts.path.startswith(entry_parts.path))


def allowed_redirect(uri: Any) -> bool:
    """Whether ``uri`` is a redirect URI the allow-list admits (deny by
    default: an empty list admits nothing)."""
    parts = clean_uri(uri)
    if parts is None:
        return False
    return any(_matches(entry, uri, parts) for entry in _entries())


def where(uri: Any) -> str:
    """Scheme and host of a refused URI for the log; never path or query."""
    if not isinstance(uri, str):
        return "<not a string>"
    try:
        parts = urlsplit(uri[:MAX_URI])
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unreadable>"
    scheme = parts.scheme if SCHEME.fullmatch(parts.scheme or "") else "<unreadable>"
    host = host if re.fullmatch(r"[a-z0-9.\-\[\]:]*", host) else "<unreadable>"
    return f"{scheme}://{host}{port}"


def with_params(uri: str, params: Mapping[str, str]) -> str:
    sep = "&" if urlsplit(uri).query else "?"
    return uri + sep + urlencode(params)
