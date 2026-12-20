"""Text lengths as SAP HANA counts them: UTF-16 code units.

HANA's ``NVARCHAR(n)`` holds ``n`` UTF-16 code units, so a character outside
the Basic Multilingual Plane (an emoji, a CJK Extension B ideograph) takes two
of them, while Python, PostgreSQL and SQLite count it as one. A value cut to
``n`` code points can therefore still be refused by HANA. Standard library
only, no ``agents.*`` import, so ``agents.auth`` and ``agents.db`` share it.
"""

from __future__ import annotations

_BMP_MAX = 0xFFFF


def utf16_units(text: str) -> int:
    """The number of UTF-16 code units of ``text`` (two per astral character)."""
    return sum(2 if ord(ch) > _BMP_MAX else 1 for ch in text)


def cut_utf16(text: str, units: int) -> str:
    """The longest prefix of ``text`` of at most ``units`` UTF-16 code units.

    Cut between characters only: an astral character that does not fit whole
    is left out, never split into half a surrogate pair.
    """
    if len(text) * 2 <= units:
        return text
    used = 0
    for index, ch in enumerate(text):
        used += 2 if ord(ch) > _BMP_MAX else 1
        if used > units:
            return text[:index]
    return text
