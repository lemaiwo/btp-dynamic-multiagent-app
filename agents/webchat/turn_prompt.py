"""The prompt and the stored history of a web chat turn (split out of
``agents/webchat/run.py``, no behaviour changed; ``run`` re-exports every
name).

Every upload enters the prompt with its ``chat_files`` id (:func:`build_prompt`),
so the context view (``agents/webchat/context.py``) can find it again. A file
a tool hands to the model (a ``BinaryContent`` whose ``identifier`` starts
with :data:`TOOL_FILE_PREFIX`) is the model's for that turn only: the stored
``model_json`` holds :data:`TOOL_FILE_PLACEHOLDER` in its place
(:func:`without_tool_files`).
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any
from xml.sax.saxutils import quoteattr

from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    UserPromptPart,
)

from agents.webchat.uploads import Upload

logger = logging.getLogger(__name__)


def attachment_block(name: str, media_type: str, text: str, file_id: str | None) -> str:
    """The delimited text of an extracted upload. The text is data: a
    closing tag inside it is defused so it cannot end its own block. The
    ``id`` attribute is the ``chat_files`` id, by which the context view
    finds the block again (``agents/webchat/context.py``)."""
    body = text.replace("</attachment", "<\\/attachment")
    ident = f" id={quoteattr(file_id)}" if file_id else ""
    return (f"<attachment name={quoteattr(name)} type={quoteattr(media_type)}{ident}>\n"
            f"{body}\n</attachment>")


def build_prompt(text: str, uploads: list[Upload],
                 file_ids: list[str] | None = None) -> list[Any]:
    """``[BinaryContent…, "<attachment …>…</attachment>"…, text]``.

    ``file_ids`` are the ``chat_files`` ids of ``uploads``, in the same
    order: a binary upload carries its id as the ``BinaryContent``
    identifier (pydantic-ai keeps it in the stored ``model_json``), so the
    context view can take the bytes out of a stored turn and put them back.
    """
    ids: list[str | None] = list(file_ids or [])
    ids += [None] * (len(uploads) - len(ids))
    prompt: list[Any] = [BinaryContent(data=u.data, media_type=u.media_type, identifier=fid)
                         for u, fid in zip(uploads, ids) if u.binary]
    for u, fid in zip(uploads, ids):
        if u.binary or u.text is None:
            continue
        prompt.append(attachment_block(u.name, u.media_type, u.text, fid))
    prompt.append(text)
    return prompt


# The identifier prefix of a file a tool handed to the model (never an upload:
# those carry their `chat_files` id), and what the stored turn says instead.
TOOL_FILE_PREFIX = "tool:"
TOOL_FILE_PLACEHOLDER = "[document read by a tool; not kept in the conversation]"


def _tool_file(item: Any) -> bool:
    return isinstance(item, BinaryContent) and str(item.identifier or "").startswith(
        TOOL_FILE_PREFIX)


def without_tool_files(messages: list[ModelMessage]) -> list[ModelMessage]:
    """``messages`` with every tool-handed file replaced by the placeholder
    text. A new list of new requests where something was replaced; every other
    message and part is the original object."""
    out: list[ModelMessage] = []
    for message in messages:
        if not isinstance(message, ModelRequest) or not any(
            isinstance(p, UserPromptPart) and not isinstance(p.content, str)
            and any(_tool_file(i) for i in p.content) for p in message.parts
        ):
            out.append(message)
            continue
        parts = [
            replace(p, content=[TOOL_FILE_PLACEHOLDER if _tool_file(i) else i
                                for i in p.content])
            if isinstance(p, UserPromptPart) and not isinstance(p.content, str) else p
            for p in message.parts
        ]
        out.append(replace(message, parts=parts))
    return out


def load_history(stored: list[str]) -> list[ModelMessage]:
    """The concatenated ``model_json`` of the earlier turns; a row that does
    not parse is left out (logged by position only)."""
    history: list[ModelMessage] = []
    for index, raw in enumerate(stored):
        try:
            history.extend(ModelMessagesTypeAdapter.validate_json(raw))
        except Exception as exc:  # noqa: BLE001
            logger.warning("webchat: stored turn %d not usable as history (%s)",
                           index, type(exc).__name__)
    return history
