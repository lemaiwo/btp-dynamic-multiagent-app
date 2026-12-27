"""The one Microsoft Graph client of the connector library (``outlook_mail``,
``outlook_calendar``, ``teams``, ``sharepoint``): every call is the signed-in
user's own.

**Identity.** :class:`SignedInAuth` hands each request to
``agents.oauth2.PerUserOAuth2Auth`` on the entry's sign-in key
(``types.ConnectorType.sign_in_key``, shared by mail and calendar on one app
registration), with the spec ``oauth2.find_oauth_spec`` answers for that key.
The token is read under the bound ``current_principal``, which must be the
owner the client was made for (``signin.token_owner()``): no owner, no spec,
no token, or a principal that is not the owner is
``OAuthAuthorizationRequired`` before anything is sent (the turn turns it into
the sign-in part, an executor into ``sign_in_required``). There is no
application-level fallback and never another user's token.

**Transport.** Only ``https://graph.microsoft.com/v1.0``; no redirect is
followed (a 3xx is a failure); ``trust_env`` off; one deadline of
:data:`TIMEOUT_SECONDS` per request (``asyncio.timeout``, told apart from the
callee's own ``TimeoutError``); a 2xx answer is streamed up to
:data:`MAX_BYTES` and must be a JSON object; **the body of an error status is
never read**. Ids go into a path only as ONE percent-encoded segment
(:func:`segment`: ``[A-Za-z0-9_=+/-]{1,512}``, ``/`` sent as ``%2F``). httpx's
request line (it names the path and the query) is kept out of the log by the
contextvar filter of ``agents/bitbucket_tools.py``.

**Reads and writes.** :meth:`GraphClient.read` (GET) repeats a 429 after its
``Retry-After`` (whole seconds, at most :data:`RETRY_AFTER_MAX`; none given:
:data:`RETRY_AFTER_DEFAULT`) at most :data:`READ_RETRIES` times.
:meth:`GraphClient.write` sends ONCE: nothing is repeated (the auth's one
repeat after a 401 is a request Graph refused). A write whose request may
have left and whose answer is not the expected one (a 5xx, a 3xx, another
2xx, a timeout or a lost connection after sending) is ``outcome_unknown``;
a connection that was never made is ``unreachable`` (``sent`` False).
:meth:`GraphClient.put_content` is the same one write with a raw body (a
file's bytes) and a literal query appended unencoded
(``@microsoft.graph.conflictBehavior=fail``: Graph replaces an existing name
by default, so every upload sends it). :meth:`GraphClient.next_page` reads an
``@odata.nextLink`` as given, only when it lies below ``GRAPH_BASE``
(:func:`is_next_link`); any other link is refused before anything is sent and
is never logged.

Every failure is a :class:`GraphError` with a code of
``mail_contract.ERROR_MESSAGES`` (and the HTTP status for the caller's own
mapping, e.g. 412 of an ``If-Match``); never Graph's text. Log lines name the
step and the status or exception class only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import quote

import httpx

from agents.auth import current_principal
from agents.bitbucket_tools import install_request_log_filter, request_log_quiet
from agents.connectors.mail_contract import ArgumentError
from agents.oauth2 import OAuthAuthorizationRequired, PerUserOAuth2Auth, find_oauth_spec

logger = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TIMEOUT_SECONDS = 30.0
MAX_BYTES = 4 * 1024 * 1024
READ_RETRIES = 3
# A read right before a send (a draft, an event's etag): its own short
# deadline and no retry, inside the confirmation's 60 s, so a slow Graph is a
# refusal before anything left, never an unknown outcome.
PRE_SEND_TIMEOUT_SECONDS = 15.0
RETRY_AFTER_MAX = 10
RETRY_AFTER_DEFAULT = 2
ID_RE = re.compile(r"[A-Za-z0-9_=+/-]{1,512}")
# put_content's own arguments (the caller's code, never model text): a path
# below GRAPH_BASE without a query or fragment (ids and names already
# percent-encoded), a literal query, a media type.
# A PUT path: printable path characters, a "%" only as a percent-escape.
_PUT_PATH_RE = re.compile(r"/(?!/)(?:[A-Za-z0-9_.~!*'()@:,;=+$/-]|%[0-9A-Fa-f]{2}){1,2048}")
# Graph's simple-upload size; every caller bounds its uploads lower (the
# sharepoint type at files_contract.UPLOAD_MAX_BYTES, 10 MB): the last guard.
PUT_MAX_BYTES = 250 * 1024 * 1024
_PUT_QUERY_RE = re.compile(r"[A-Za-z0-9@._~$=&:-]{1,256}")
MEDIA_TYPE_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}")
NEXT_LINK_MAX = 4096

# Failures that say the request never left: no connection was made.
_NEVER_LEFT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
               httpx.UnsupportedProtocol)

# Tests set an httpx transport here; None is the network.
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# Tests replace it to skip the waits of a 429.
sleep = _sleep


class GraphError(Exception):
    """A failed Graph call: a fixed ``code``, the HTTP ``status`` when Graph
    answered, and ``sent``: whether a write may have reached Graph."""

    def __init__(self, code: str, *, status: int | None = None, sent: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.sent = sent


def segment(value: Any, argument: str) -> str:
    """An id as ONE path segment, percent-encoded; ``ArgumentError`` for any
    value not of the id form (never repeated in the refusal)."""
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ArgumentError(argument, "not an id this service gave")
    return quote(value, safe="")


def is_id(value: Any) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def _dot_segment(path: str) -> bool:
    """A ``.`` or ``..`` segment, plain, or any percent-encoded dot at all
    (``%2e``, which a server may decode into a dot segment). Coarse on
    purpose: an id or a name with an encoded dot is refused too, which only
    fails closed (the callers encode no dots)."""
    return any(part in (".", "..") for part in path.split("/")) or "%2e" in path.lower()


def is_next_link(link: Any) -> bool:
    """An ``@odata.nextLink`` this client follows: a string of at most
    :data:`NEXT_LINK_MAX` printable ASCII characters (no blank, ``\\`` or
    ``#``) that starts with ``GRAPH_BASE + "/"`` (so the scheme, host and
    port are Graph's and no userinfo can come in) and whose path holds no
    ``.`` or ``..`` segment, plain or percent-encoded (a path that would
    leave ``/v1.0`` once normalised)."""
    if not isinstance(link, str) or len(link) > NEXT_LINK_MAX:
        return False
    if not link.startswith(GRAPH_BASE + "/"):
        return False
    if any(not 0x21 <= ord(c) <= 0x7E for c in link) or "\\" in link or "#" in link:
        return False
    path = link[len(GRAPH_BASE):].split("?", 1)[0]
    return not _dot_segment(path)


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------
class SignedInAuth(httpx.Auth):
    """``PerUserOAuth2Auth`` on ``sign_in_key`` for ``owner`` only (see the
    module); the spec is looked up at the first request, so building a
    toolset needs no database read."""

    requires_response_body = False

    def __init__(self, sign_in_key: str | None, owner: str | None) -> None:
        self.sign_in_key = sign_in_key or ""
        self.owner = owner

    async def async_auth_flow(self, request: httpx.Request):  # type: ignore[override]
        key = self.sign_in_key
        if not key or not self.owner or current_principal.get() != self.owner:
            raise OAuthAuthorizationRequired(key, None, reason="no-principal")
        spec = await find_oauth_spec(key)
        if spec is None:
            raise OAuthAuthorizationRequired(key, None, reason="no-spec")
        flow = PerUserOAuth2Auth(key, spec).async_auth_flow(request)
        outgoing = await flow.__anext__()
        while True:
            response = yield outgoing
            try:
                outgoing = await flow.asend(response)
            except StopAsyncIteration:
                return


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------
def _retry_after(response: httpx.Response) -> int | None:
    """Whole seconds of ``Retry-After``; None for any other form."""
    value = response.headers.get("retry-after")
    if value is None:
        return RETRY_AFTER_DEFAULT
    value = value.strip()
    return int(value) if value.isdigit() and len(value) <= 6 else None


def status_code(status: int) -> str:
    """The code of a refused read (or a write Graph refused without
    processing it)."""
    if status == 403:
        return "forbidden"
    if status in (404, 410):
        return "not_found"
    if status == 429:
        return "throttled"
    return "provider_error"


class GraphClient:
    """One user's Graph client for one turn or one execution; close it with
    :meth:`aclose`."""

    def __init__(self, auth: httpx.Auth, *, sign_in_key: str = "") -> None:
        self.sign_in_key = sign_in_key
        self._own: tuple[str, ...] | None = None
        self._http = httpx.AsyncClient(
            base_url=GRAPH_BASE, auth=auth, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(TIMEOUT_SECONDS), transport=HTTP_TRANSPORT)

    @classmethod
    def for_user(cls, sign_in_key: str | None, owner: str | None) -> GraphClient:
        return cls(SignedInAuth(sign_in_key, owner), sign_in_key=sign_in_key or "")

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- one exchange -----------------------------------------------------
    async def _exchange(self, method: str, path: str, *, params: dict[str, Any] | None,
                        headers: dict[str, str] | None, body: Any,
                        content: bytes | None = None,
                        deadline: float = TIMEOUT_SECONDS,
                        ) -> tuple[int, Any, int | None]:
        """``(status, parsed JSON of a 2xx answer or None, Retry-After)``.
        Raises httpx's transport errors, ``TimeoutError`` (ours: the
        caller checks :data:`_expired`), ``OAuthAuthorizationRequired`` and
        :class:`GraphError` for a 2xx answer that is too large or no JSON
        object."""
        install_request_log_filter()
        quiet = request_log_quiet.set(True)
        try:
            async with asyncio.timeout(deadline):
                async with self._http.stream(method, path, params=params, headers=headers,
                                             json=body, content=content) as response:
                    status = response.status_code
                    if status == 401:
                        raise OAuthAuthorizationRequired(self.sign_in_key, None,
                                                         reason="rejected-401")
                    if not 200 <= status < 300:
                        return status, None, _retry_after(response)
                    data = await _read_capped(response, status)
                    return status, data, None
        finally:
            request_log_quiet.reset(quiet)

    # -- reads ------------------------------------------------------------
    async def read(self, path: str, *, params: dict[str, Any] | None = None,
                   headers: dict[str, str] | None = None, method: str = "GET",
                   body: Any = None, retries: int = READ_RETRIES,
                   deadline: float = TIMEOUT_SECONDS) -> dict[str, Any]:
        """A read whose answer is a JSON object; a 429 is repeated up to
        ``retries`` times (see the module). A GET, or a POST that changes
        nothing (``findMeetingTimes``). :class:`GraphError` for every failure.
        Before a send: ``retries=0`` and :data:`PRE_SEND_TIMEOUT_SECONDS`."""
        for attempt in range(retries + 1):
            try:
                status, data, retry_after = await self._exchange(
                    method, path, params=params, headers=headers, body=body,
                    deadline=deadline)
            except (OAuthAuthorizationRequired, GraphError):
                raise
            except (httpx.TransportError, TimeoutError) as exc:
                logger.warning("graph: a read failed (%s)", type(exc).__name__)
                raise GraphError("unreachable") from None
            if 200 <= status < 300:
                if not isinstance(data, dict):
                    raise GraphError("provider_error", status=status)
                return data
            if (status == 429 and attempt < retries and retry_after is not None
                    and retry_after <= RETRY_AFTER_MAX):
                await sleep(retry_after)
                continue
            logger.info("graph: a read was refused (status %s)", status)
            raise GraphError(status_code(status), status=status)
        raise GraphError("throttled", status=429)  # pragma: no cover - loop returns

    async def read_before_send(self, path: str, *, params: dict[str, Any] | None = None,
                               headers: dict[str, str] | None = None) -> dict[str, Any]:
        """The read an executor makes right before its one write."""
        return await self.read(path, params=params, headers=headers, retries=0,
                               deadline=PRE_SEND_TIMEOUT_SECONDS)

    async def own_addresses(self) -> tuple[str, ...]:
        """The signed-in mailbox's own addresses (``GET /me``: ``mail`` and
        ``userPrincipalName``, lower-case), read once per client (one turn).
        Nothing when they cannot be read: a caller that removes the user from
        a recipient list then removes nobody, never a real recipient."""
        if self._own is None:
            try:
                me = await self.read("/me", params={"$select": "mail,userPrincipalName"})
            except GraphError:
                return ()
            found = [me.get(k) for k in ("mail", "userPrincipalName")]
            self._own = tuple(sorted({v.lower() for v in found
                                      if isinstance(v, str) and "@" in v}))
        return self._own

    async def next_page(self, link: Any) -> dict[str, Any]:
        """The next page of a list: a GET of the ``@odata.nextLink`` Graph
        answered, as given, like :meth:`read`. Only a link of
        :func:`is_next_link`'s form is followed; any other is
        ``GraphError("provider_error")`` before anything is sent, and the link
        is never logged (it may carry a search or a skip token)."""
        if not is_next_link(link):
            raise GraphError("provider_error")
        return await self.read(link)

    # -- writes -----------------------------------------------------------
    async def write(self, method: str, path: str, *, body: Any = None,
                    headers: dict[str, str] | None = None,
                    expect: tuple[int, ...] = (202,)) -> dict[str, Any] | None:
        """One write, sent ONCE; the parsed answer of an expected status (None
        when it has no body). :class:`GraphError` otherwise: ``sent`` False
        and the code of :func:`status_code` for a 4xx Graph refused (or a
        connection never made: ``unreachable``), ``outcome_unknown`` with
        ``sent`` True when it may have been processed."""
        return await self._send_once(method, path, body=body, headers=headers,
                                     expect=expect)

    async def put_content(self, path: str, data: bytes, media_type: str, *, query: str,
                          expect: tuple[int, ...] = (201,),
                          deadline: float = TIMEOUT_SECONDS) -> dict[str, Any] | None:
        """One raw-bytes ``PUT`` (a file's content), sent ONCE under the rules
        of :meth:`write`. ``query`` is appended to ``path`` literally, never
        encoded (``@microsoft.graph.conflictBehavior=fail``: Graph's default
        for an existing name is to replace it). ``path``, ``query`` and
        ``media_type`` are the caller's code, never model text: a value of
        another form is a ``ValueError`` before anything is sent."""
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("put_content: data must be bytes")
        if len(data) > PUT_MAX_BYTES:
            raise ValueError("put_content: data is larger than one PUT takes")
        if (not isinstance(path, str) or not _PUT_PATH_RE.fullmatch(path)
                or _dot_segment(path)):
            raise ValueError("put_content: path must be a Graph path without a query")
        if not isinstance(query, str) or not _PUT_QUERY_RE.fullmatch(query):
            raise ValueError("put_content: query must be a literal query string")
        if not isinstance(media_type, str) or not MEDIA_TYPE_RE.fullmatch(media_type):
            raise ValueError("put_content: media_type must be a media type")
        # bytes(data) is the object itself for bytes; a bytearray is copied
        # once, so the caller cannot change what is sent while it is sent.
        return await self._send_once("PUT", f"{path}?{query}", content=bytes(data),
                                     headers={"Content-Type": media_type},
                                     expect=expect, deadline=deadline)

    async def _send_once(self, method: str, path: str, *, body: Any = None,
                         content: bytes | None = None,
                         headers: dict[str, str] | None = None,
                         expect: tuple[int, ...] = (202,),
                         deadline: float = TIMEOUT_SECONDS) -> dict[str, Any] | None:
        """The one-write rule of :meth:`write` and :meth:`put_content`."""
        try:
            status, data, _retry = await self._exchange(method, path, params=None,
                                                        headers=headers, body=body,
                                                        content=content, deadline=deadline)
        except OAuthAuthorizationRequired:
            raise
        except GraphError as exc:
            # A 2xx answer we could not read: it was processed.
            raise GraphError("outcome_unknown", status=exc.status, sent=True) from None
        except _NEVER_LEFT as exc:
            logger.warning("graph: a write was not sent (%s)", type(exc).__name__)
            raise GraphError("unreachable") from None
        except (httpx.TransportError, TimeoutError) as exc:
            logger.warning("graph: a write may have been sent (%s)", type(exc).__name__)
            raise GraphError("outcome_unknown", sent=True) from None
        if status in expect:
            return data if isinstance(data, dict) else None
        if 400 <= status < 500:
            logger.info("graph: a write was refused (status %s)", status)
            raise GraphError(status_code(status), status=status)
        logger.warning("graph: a write had an unexpected answer (status %s)", status)
        raise GraphError("outcome_unknown", status=status, sent=True)


def outcome_of(exc: GraphError) -> str:
    """The outcome code of a failed call of an executor
    (``confirmations.FAILURE_OUTCOMES`` or ``outcome_unknown``): a write that
    may have reached Graph is unknown; everything else was not sent."""
    if exc.sent or exc.code == "outcome_unknown":
        return "outcome_unknown"
    if exc.code in ("forbidden", "not_found", "throttled"):
        return exc.code
    return "provider_error"


async def account_label(sign_in_key: str | None, owner: str | None) -> str:
    """The "Connected as" label of the owner's token of ``sign_in_key`` (the
    card's account); "" when there is none or it cannot be read."""
    if not sign_in_key or not owner:
        return ""
    try:
        from agents.db import SessionLocal, get_user_tokens

        async with SessionLocal() as db:
            tokens = await get_user_tokens(db, owner, [sign_in_key])
    except Exception as exc:  # noqa: BLE001 - the card then names no account
        logger.warning("graph: the account label could not be read (%s)",
                       type(exc).__name__)
        return ""
    label = getattr(tokens.get(sign_in_key), "account_label", None)
    return label if isinstance(label, str) else ""


async def lacks_write_consent(sign_in_key: str | None, owner: str | None,
                              needed: tuple[str, ...]) -> bool:
    """True when the owner's stored token of ``sign_in_key`` records a scope
    that lacks one of ``needed`` (``signin.lacks_consent``): the sign-in was
    made before the entry allowed this write, so the executor answers "sign
    in again" before anything is sent instead of Graph's 403. A token whose
    scope is not recorded, or a read that fails, is not judged here (the call
    decides; a 403 is the fixed ``forbidden``)."""
    if not sign_in_key or not owner:
        return False
    try:
        from agents.connectors.signin import lacks_consent
        from agents.db import SessionLocal, get_user_tokens

        async with SessionLocal() as db:
            tokens = await get_user_tokens(db, owner, [sign_in_key])
    except Exception as exc:  # noqa: BLE001 - the call then decides
        logger.warning("graph: the token's scope could not be read (%s)", type(exc).__name__)
        return False
    scope = getattr(tokens.get(sign_in_key), "scope", None)
    return lacks_consent(scope if isinstance(scope, str) else None, needed)


async def _read_capped(response: httpx.Response, status: int) -> Any:
    """The JSON of a 2xx answer, read up to :data:`MAX_BYTES`; an empty body
    is None (202, 204)."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_BYTES:
            raise GraphError("result_too_large", status=status)
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        raise GraphError("provider_error", status=status) from None


__all__ = [
    "GRAPH_BASE", "GraphClient", "GraphError", "ID_RE", "MAX_BYTES", "MEDIA_TYPE_RE",
    "NEXT_LINK_MAX", "PUT_MAX_BYTES",
    "PRE_SEND_TIMEOUT_SECONDS", "READ_RETRIES", "SignedInAuth", "TIMEOUT_SECONDS",
    "account_label", "is_id", "is_next_link", "lacks_write_consent", "outcome_of", "segment",
    "status_code",
]
