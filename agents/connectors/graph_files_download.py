"""The download of a SharePoint / OneDrive file's bytes for the ``sharepoint``
connector (``graph_files.py`` and, later, the PDF and page readers).

Graph hands every drive item a pre-authenticated
``@microsoft.graph.downloadUrl`` ("authentication isn't required with this
URL", valid for about an hour): **the URL itself is the credential**. So it is

* fetched only by a client of its own (:func:`download`): no auth, no
  ``Authorization`` or other header of ours, no redirect followed (a 3xx is a
  refusal, its ``Location`` never requested), ``trust_env`` off (no proxy or
  netrc from the environment), one deadline of :data:`TIMEOUT_SECONDS`, the
  body streamed and refused once it passes the caller's ``cap``;
* sent only when it is ``https`` on the default port, without userinfo, and
  its host is a ``*.sharepoint.com`` host equal to the host of the item's own
  ``webUrl`` (:func:`checked_url`; the item read through Graph names that
  host, so a download URL that points elsewhere is never followed);
* never logged, stored, returned or put into an error: httpx's request line
  is kept out of the log by ``agents.sharepoint_tools.quiet_request_lines``,
  set and reset in the coroutine that sends; log lines name the step and the
  status or the exception class only.

Every failure is a :class:`DownloadError` with a fixed code of
``files_contract.ERROR_MESSAGES``: ``provider_error`` (a URL refused by the
host rule, an answer other than 200), ``file_too_large`` (past ``cap``),
``unreachable`` (a transport error or the deadline).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from agents.connectors.files_contract import split_sharepoint_url

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 60.0
URL_MAX = 8192
_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.sharepoint\.com")

# Tests set an httpx transport here; None is the network.
DOWNLOAD_TRANSPORT: httpx.AsyncBaseTransport | None = None


class DownloadError(Exception):
    """A refused or failed download: a fixed ``code``, never the URL."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def checked_url(url: Any, web_url: Any) -> str | None:
    """``url`` when it may be fetched (see the module), else ``None``. Read
    from the RAW strings: printable ASCII only (no blank, backslash or ``#``),
    at most :data:`URL_MAX` characters, scheme ``https``, the network location
    exactly a lower-case ``*.sharepoint.com`` host (so no userinfo and no
    port, not even ``:443``), equal to the host of ``web_url``."""
    if not isinstance(url, str) or not url or len(url) > URL_MAX:
        return None
    if any(not 0x21 <= ord(c) <= 0x7E for c in url) or "\\" in url or "#" in url:
        return None
    item = split_sharepoint_url(web_url)
    if item is None:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or not _HOST_RE.fullmatch(parts.netloc):
        return None
    if parts.netloc != item[0]:
        return None
    return url


async def download(url: Any, *, web_url: Any, cap: int) -> bytes:
    """The bytes behind a drive item's pre-authenticated download URL, at most
    ``cap`` of them; :class:`DownloadError` otherwise (see the module)."""
    from agents.sharepoint_tools import quiet_request_lines

    target = checked_url(url, web_url)
    if target is None:
        logger.warning("connector files: a download location was refused (host rule)")
        raise DownloadError("provider_error")
    chunks: list[bytes] = []
    size = 0
    deadline = asyncio.timeout(TIMEOUT_SECONDS)
    # The request line names the URL: set and reset in this coroutine.
    with quiet_request_lines():
        try:
            async with deadline, httpx.AsyncClient(
                    follow_redirects=False, trust_env=False,
                    timeout=httpx.Timeout(TIMEOUT_SECONDS),
                    transport=DOWNLOAD_TRANSPORT) as client:
                async with client.stream("GET", target) as response:
                    if response.status_code != 200:
                        # The body of another status is never read.
                        logger.info("connector files: a download was refused (status %s)",
                                    response.status_code)
                        raise DownloadError("provider_error")
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > cap:
                            raise DownloadError("file_too_large")
                        chunks.append(chunk)
        except DownloadError:
            raise
        except (httpx.HTTPError, TimeoutError) as exc:
            logger.warning("connector files: a download failed (%s)",
                           "deadline" if deadline.expired() else type(exc).__name__)
            raise DownloadError("unreachable") from None
        except Exception as exc:  # noqa: BLE001 - one code, the class in the log
            logger.warning("connector files: a download failed unexpectedly (%s)",
                           type(exc).__name__)
            raise DownloadError("provider_error") from None
    return b"".join(chunks)


__all__ = ["DOWNLOAD_TRANSPORT", "DownloadError", "TIMEOUT_SECONDS", "URL_MAX", "checked_url",
           "download"]
