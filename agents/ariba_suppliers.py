"""Supplier ids of ``builtin:ariba`` that are not of the accepted id form.

On a real realm (2026-12-17) about 8% of closed RFPs have invitation ids in
the form of an e-mail address (one ``@``, 11 to 40 characters); ``is_id``
refuses the ``@`` and such suppliers used to be dropped from ``get_event``
without a word. Now:

**Our id** (:func:`opaque_supplier_id`, :func:`shown_ids`). An invitation id
that is not of the accepted form but is usable (:func:`usable_invitation_id`:
text of 1 to ``MAX_INVITATION_ID_CHARS`` characters without a control,
format or separator character, not dots alone) is shown as ``s`` plus the
first ``SUPPLIER_ID_CHARS`` hex digits of a SHA-256 over the event id and the
invitation id: of the accepted form, stable across runs, restarts and app
instances (a shared register keys its rows on it). It is lengthened two
digits at a time while it equals a real id of the same event or another
invitation's id of ours at that length; the length is decided from the set of
the event's ids, so the order of the rows changes nothing. An id of the
accepted form is shown as it is (byte for byte what it always was).

**Where the real id goes**: only into the request path, as ONE segment
(:func:`supplier_segment`). RFC 3986 allows a literal ``@`` in a path segment
(``pchar``), and ``@`` is a reserved character, so ``%40`` is not guaranteed
to mean the same to a server: the segment keeps ``@`` literal and
percent-encodes every other character outside the unreserved set (``/`` as
``%2F``). To send ``%40`` instead, set ``SEGMENT_SAFE = ""``. Measured on a
real realm (2026-12-17, 5 suppliers, 3 events): Ariba answers 200 to both
forms, on ``supplierBids/{supplier}`` and on the attachment download.
``list_documents`` reads the event-wide ``supplierBids`` and keeps the rows
whose ``invitationId`` equals the resolved real id exactly, as Ariba sends it
(no case folding: the same address in another case is another id; no
difference between the two answers has been seen). The client's
auth (``BitbucketAuth``) moves the request by its raw path, so neither the
auth nor httpx decodes or splits it. The address never reaches the model, an
answer, an error, a log line, stored activity, a file name or the shelf: all
of them carry our id.

Standard library only at import (``agents.ariba_tools`` imports this module).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any, Iterable
from urllib.parse import quote

SUPPLIER_ID_CHARS = 12
MAX_INVITATION_ID_CHARS = 256
# Characters a supplier path segment keeps literal besides the unreserved ones
# (see the module docstring); "" sends `@` as `%40`.
SEGMENT_SAFE = "@"
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"})
_DOTS_RE = re.compile(r"\.+")


def usable_invitation_id(value: Any) -> bool:
    """An invitation id that can be sent as one path segment: text of 1 to
    ``MAX_INVITATION_ID_CHARS`` characters without a control, format or
    separator character, and not dots alone (a dot segment)."""
    return (isinstance(value, str) and 1 <= len(value) <= MAX_INVITATION_ID_CHARS
            and not any(unicodedata.category(ch) in _REFUSED_CATEGORIES for ch in value)
            and _DOTS_RE.fullmatch(value) is None)


def opaque_supplier_id(event_id: str, invitation_id: str, *,
                       length: int = SUPPLIER_ID_CHARS) -> str:
    """``s`` and the first ``length`` hex digits of a SHA-256 over the event
    id and the invitation id."""
    joined = f"{event_id}\0{invitation_id}".encode("utf-8")
    return "s" + hashlib.sha256(joined).hexdigest()[:length]


def shown_ids(event_id: str, invitation_ids: Iterable[Any], *,
              start: int = SUPPLIER_ID_CHARS) -> dict[str, str]:
    """Each usable invitation id of one event -> the id the model is shown.

    ``start`` is the first length tried (a test seam). Order independent: an
    id of ours takes the shortest length at which it is neither a real id of
    the event nor the id of another of ours at that same length."""
    from agents.ariba_tools import is_id

    ids = list(dict.fromkeys(i for i in invitation_ids if usable_invitation_id(i)))
    real = {i for i in ids if is_id(i)}
    shown = {i: i for i in real}
    odd = [i for i in ids if i not in real]
    for invitation_id in odd:
        for length in range(start, 64, 2):
            mine = opaque_supplier_id(event_id, invitation_id, length=length)
            if mine in real:
                continue
            if any(opaque_supplier_id(event_id, other, length=length) == mine
                   for other in odd if other != invitation_id):
                continue
            shown[invitation_id] = mine
            break
        # 63 hex digits of a SHA-256 do not collide: such an id would stay unshown.
    return shown


def supplier_answer(event_id: str, rows: list[dict[str, Any]]
                    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The ``suppliers`` of ``get_event`` for the invitation rows of one event,
    and shown id (ours or the real one) -> real invitation id. Every row is
    answered: one whose id cannot be used has ``supplier`` null and
    ``not_checked`` true (its documents cannot be listed); a row of the
    accepted form is answered exactly as it always was."""
    from agents.ariba_tools import MAX_NAME_CHARS, MAX_WORD_CHARS, _obj, _text, _timestamp

    shown = shown_ids(event_id, (row.get("invitationId") for row in rows))
    answer = []
    for row in rows:
        real = row.get("invitationId")
        sid = shown.get(real) if usable_invitation_id(real) else None
        entry: dict[str, Any] = {
            "supplier": sid,
            "name": _text(_obj(row.get("organization")).get("name"), MAX_NAME_CHARS),
            "responded": row.get("hasBid") is True,
            "bid_status": _text(row.get("supplierBidStatus"), MAX_WORD_CHARS),
            "submitted": _timestamp(row.get("submissionDate"))}
        if sid is None:
            entry["not_checked"] = True
        answer.append(entry)
    return answer, {mine: real for real, mine in shown.items()}


def supplier_segment(invitation_id: str) -> str:
    """The real invitation id as ONE path segment (see the module docstring)."""
    return quote(invitation_id, safe=SEGMENT_SAFE)
