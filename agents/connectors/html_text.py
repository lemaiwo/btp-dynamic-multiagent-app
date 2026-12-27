"""HTML as plain text for the connector library: a Gmail body
(``gmail_mail``), a Teams message and the like. Standard library only.

Blocks and ``<br>`` become line breaks, scripts, styles, ``head`` and
``title`` are dropped, entities are decoded, runs of blanks folded and more
than one empty line made one. Nothing is fetched or executed: the parser is
the standard library's ``HTMLParser``, and markup it cannot read to its end
is read as far as it goes (one WARNING, no text of the markup). At most
``limit`` characters of the markup are converted; when there was more, the
text ends with :data:`HTML_CUT_NOTE`. CPU work: call it in a worker thread.
"""

from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from typing import Any

logger = logging.getLogger(__name__)

HTML_MAX_CHARS = 1_000_000
HTML_CUT_NOTE = "[The rest of this formatted message was not converted to text.]"

_BLANK_RUN = re.compile(r"\n{3,}")
_SPACE_RUN = re.compile(r"[ \t]+")


class _Text(HTMLParser):
    """HTML of a message body as plain text: blocks and ``<br>`` become line
    breaks, scripts and styles go, entities are decoded."""

    _SKIP = frozenset({"script", "style", "head", "title"})
    _BREAK = frozenset({"br", "p", "div", "li", "tr", "table", "blockquote",
                        "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self.skip += 1
        elif tag in self._BREAK:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self._BREAK:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.out.append(data)


def html_text(markup: str, limit: int = HTML_MAX_CHARS) -> str:
    """At most ``limit`` characters of ``markup`` as text, then
    :data:`HTML_CUT_NOTE` when there was more."""
    cut = len(markup) > limit
    parser = _Text()
    try:
        parser.feed(markup[:limit])
        parser.close()
    except Exception:  # noqa: BLE001 - a malformed body is read as far as it goes
        logger.warning("connectors: an HTML body could not be read to its end")
    lines = (_SPACE_RUN.sub(" ", line).strip() for line in "".join(parser.out).split("\n"))
    text = _BLANK_RUN.sub("\n\n", "\n".join(lines)).strip()
    return f"{text}\n\n{HTML_CUT_NOTE}" if cut else text


__all__ = ["HTML_CUT_NOTE", "HTML_MAX_CHARS", "html_text"]
