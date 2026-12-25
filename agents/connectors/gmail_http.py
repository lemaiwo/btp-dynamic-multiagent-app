"""The Gmail REST client of the ``gmail`` connector type
(``agents/connectors/gmail_mail.py``): one call at a time over the signed-in
user's own client.

* The token is the user's: ``PerUserOAuth2Auth`` on the entry's sign-in key
  (:func:`make_client`), which reads it under ``current_principal`` and raises
  ``OAuthAuthorizationRequired`` when there is none.
* No redirect is followed; answers are streamed up to :data:`MAX_RESPONSE_BYTES`;
  one deadline per attempt (``asyncio.timeout``, ``expired()`` tells ours from
  a callee's); only reads repeat a 429 (``retries``, after ``Retry-After``,
  each wait capped at :data:`RETRY_WAIT_MAX`).
* The body of an error status is never read, with one exception: a 403's body
  (at most :data:`ERROR_PEEK_BYTES`) is parsed for Google's rate-limit reason
  codes only, so a rate-limit 403 is ``throttled`` (and a read repeats it like a
  429) rather than ``forbidden``. Nothing of that body leaves this module.
* ``GmailError.left`` says whether a request may have reached Gmail: a 5xx, a
  redirect, an odd 2xx, a timeout or a lost connection once the request was
  handed over; a connection never made (:data:`_NEVER_LEFT`) did not leave.
* httpx's request line (it carries the search text) is kept out of the log by
  the request-line filter of ``agents/bitbucket_tools.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from agents import bitbucket_tools as bb
from agents.gmail_tools import GMAIL_API
from agents.http_retry import retry_after_seconds
from agents.oauth2 import PerUserOAuth2Auth

ME = "/gmail/v1/users/me"
TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
READ_RETRIES = 3
RETRY_WAIT_MAX = 10.0
ERROR_PEEK_BYTES = 16 * 1024
# Google's reasons of a 403 that mean "not now", not "no".
RATE_LIMIT_REASONS = frozenset({
    "rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded",
})

# Failures of a request that say it never left: no connection was made.
_NEVER_LEFT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
               httpx.UnsupportedProtocol)

# Tests set an httpx transport here; None is the network.
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None
# The wait before a read is repeated after a 429 (tests replace it).
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


class GmailError(Exception):
    """A failed call: a code of ``mail_contract.ERROR_MESSAGES`` and whether
    the request may have reached Gmail (``left``)."""

    def __init__(self, code: str, *, left: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.left = left


def _status_code(status: int) -> str:
    return {401: "sign_in_required", 403: "forbidden", 404: "not_found",
            429: "throttled"}.get(status, "provider_error")


def make_client(sign_in_key: str, spec: dict[str, Any]) -> httpx.AsyncClient:
    """The user's Gmail client: their token on ``sign_in_key``, no redirect."""
    return httpx.AsyncClient(
        base_url=GMAIL_API, auth=PerUserOAuth2Auth(sign_in_key, spec),
        timeout=httpx.Timeout(TIMEOUT_SECONDS), follow_redirects=False,
        transport=HTTP_TRANSPORT)


async def _read_capped(response: httpx.Response, cap: int) -> bytes | None:
    """The body, or None once it passes ``cap`` bytes."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > cap:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _is_rate_limit(raw: bytes | None) -> bool:
    """Whether a 403's body names one of Google's rate-limit reasons."""
    try:
        error = json.loads(raw or b"").get("error") or {}
        reasons = {e.get("reason") for e in error.get("errors") or [] if isinstance(e, dict)}
    except (ValueError, AttributeError, TypeError):
        return False
    return bool(reasons & RATE_LIMIT_REASONS) or error.get("status") == "RESOURCE_EXHAUSTED"


async def _rate_limited(response: httpx.Response) -> bool:
    """A 403 that Gmail answered: whether it is a rate limit (a failure to
    read its body is "no": the 403 stands)."""
    try:
        return _is_rate_limit(await _read_capped(response, ERROR_PEEK_BYTES))
    except httpx.HTTPError:
        return False


class GmailHttp:
    """One call at a time over the user's client (see the module)."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def call(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                   payload: dict[str, Any] | None = None, retries: int = 0,
                   timeout: float | None = None) -> dict[str, Any]:
        """The JSON object Gmail answered; ``GmailError`` otherwise. A 429 (or
        a rate-limit 403) is repeated ``retries`` times (reads only). One
        deadline per attempt (:data:`TIMEOUT_SECONDS` unless ``timeout``)."""
        timeout = TIMEOUT_SECONDS if timeout is None else timeout
        attempt = 0
        while True:
            status, wait, data = await self._once(method, path, params, payload, timeout)
            if 200 <= status < 300:
                if not isinstance(data, dict):
                    raise GmailError("provider_error", left=True)
                return data
            if status == 429 and attempt < retries:
                attempt += 1
                await _sleep(wait)
                continue
            # A redirect or a 5xx: the request reached Gmail, what it did is
            # not known. A 4xx was refused.
            raise GmailError(_status_code(status), left=status >= 500 or 300 <= status < 400)

    async def _once(self, method: str, path: str, params: dict[str, Any] | None,
                    payload: dict[str, Any] | None,
                    timeout: float) -> tuple[int, float, Any]:
        bb.install_request_log_filter()
        quiet = bb.request_log_quiet.set(True)
        scope = asyncio.timeout(timeout)
        try:
            async with scope:
                async with self._http.stream(method, path, params=params,
                                             json=payload) as response:
                    status = response.status_code
                    if not 200 <= status < 300:
                        wait = min(retry_after_seconds(response, 1.0), RETRY_WAIT_MAX)
                        if status == 403 and await _rate_limited(response):
                            status = 429
                        # Any other error body is never read.
                        return status, wait, None
                    raw = await _read_capped(response, MAX_RESPONSE_BYTES)
        except TimeoutError:
            if scope.expired():
                raise GmailError("unreachable", left=True) from None
            raise
        except _NEVER_LEFT:
            raise GmailError("unreachable", left=False) from None
        except httpx.HTTPError:
            raise GmailError("unreachable", left=True) from None
        finally:
            bb.request_log_quiet.reset(quiet)
        if raw is None:
            raise GmailError("result_too_large", left=True)
        try:
            return status, 0.0, json.loads(raw)
        except ValueError:
            return status, 0.0, None


__all__ = ["GmailError", "GmailHttp", "HTTP_TRANSPORT", "ME", "READ_RETRIES",
           "TIMEOUT_SECONDS", "make_client"]
