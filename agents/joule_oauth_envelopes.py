"""Signed envelopes of the Joule MCP OAuth facade (``agents/joule_oauth.py``).

``base64url(JSON) + "." + base64url(HMAC-SHA256)``, optionally behind a
prefix. Only base64url characters and ``.``: XSUAA echoes a literal ``+`` in
``state``, and a client reads it as a space. Signed, not encrypted: a payload
holds nothing its holder may not see (the design of ``@arc-mcp/xsuaa-auth``).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from typing import Any

MAX_ENVELOPE = 32 * 1024
_B64 = re.compile(r"[A-Za-z0-9_-]+")


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(text: str) -> bytes | None:
    if not _B64.fullmatch(text):
        return None
    try:
        data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        return None
    return data if b64e(data) == text else None


def digest(value: str) -> str:
    return b64e(hashlib.sha256(value.encode()).digest())


def seal(key: bytes, payload: dict[str, Any], prefix: str = "") -> str:
    body = b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    return f"{prefix}{body}.{b64e(hmac.new(key, body.encode(), hashlib.sha256).digest())}"


def open_sealed(key: bytes, token: Any, prefix: str = "",
          max_len: int = MAX_ENVELOPE) -> dict[str, Any] | None:
    """The payload of a sealed ``token``, or ``None`` (wrong prefix, too
    long, malformed, a signature that does not match, not a JSON object)."""
    if not isinstance(token, str) or len(token) > max_len or not token.startswith(prefix):
        return None
    parts = token[len(prefix):].split(".")
    if len(parts) != 2:
        return None
    mac = b64d(parts[1])
    expected = hmac.new(key, parts[0].encode(), hashlib.sha256).digest()
    if mac is None or not hmac.compare_digest(mac, expected):
        return None
    raw = b64d(parts[0])
    try:
        payload = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None
