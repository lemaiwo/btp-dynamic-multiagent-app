"""The register of a ``builtin:sharepoint`` entry: merge rows into one shared
workbook. Pure: bytes in, bytes out, no HTTP (the caller reads and writes the
file). CPU work on a file people edit: call it through ``asyncio.to_thread``.

People write in the register's manual columns, so **losing a row or a manual
cell is the worst failure**, and the rule throughout is to refuse rather than
to guess. :func:`merge` either produces a workbook that holds every row of the
old one (blank rows aside) with every manual cell unchanged, or raises
:class:`~agents.sharepoint_workbook.Refused` and produces nothing.

**The layout** (:func:`header_of`): one sheet, ``cfg.sheet``; row 1 is the
header, exactly ``cfg.columns``, then :data:`REVIEWED_AT_COLUMN`, then
``cfg.manual_columns``, nothing else, each a text cell holding exactly that
string (shared, inline or ``t="str"`` text alike); the data rows follow.

**What is kept**: every row, and of every cell its value, its type and its
number format. **What is not kept, on purpose**: dropdowns (data
validation), conditional formatting, an Excel table object, hidden or
filtered state, row heights and column widths, wrapping, fonts, colours,
hyperlinks (the text stays) and merged cells. Refusing on those would stop
the updates as soon as somebody colours a cell. A file that holds something
whose value this module cannot carry over faithfully is ``register_layout``,
with a fixed message and hint per kind of problem (:data:`LAYOUT_PROBLEMS`,
:func:`layout_problem`; the hint for a note names the first manual column).
:func:`check_file` makes exactly these checks of a file without merging
(``check_register`` runs it before a review):

* another header, no sheet of that name, or any other sheet (hidden and
  chart sheets included: it would be dropped);
* a value to the right of the header;
* a formula or an Excel error value in any data cell (a formula's meaning
  depends on where it stands, and writing its text back would change it);
* a non-blank row with an empty key part, or a key twice (compared like the
  rows' keys, below);
* a cell note or threaded comment anywhere in the workbook (it would be
  dropped silently);
* a text longer than Excel allows (:data:`MAX_EXCEL_TEXT`), or holding a
  character openpyxl refuses to write (a control character such as a
  vertical tab, which a file can carry as ``_x000B_``);
* a key that is new by its text but would match a row once leading zeros
  are ignored in a key part that is a NUMBER on either side (below).

A sheet with nothing in it at all is an empty register. Blank rows (every
cell empty or whitespace only) are dropped. The worksheet's stored dimension
is ignored: a wrong one (a program may write ``A1``) would otherwise make the
reader stop early and the rows below it would be lost.

**Keys** compare as text, NFC, stripped and case-folded; a number compares by
its writing (``123``, ``123.0`` and ``"123"`` are one key). A matched row is
replaced in place and keeps its manual cells; a new key is appended. The key
text stored is the one given. **Leading zeros**: a key cell that holds the
number 123 may be shown as ``00123`` (a number format, or Excel's "convert to
number"); an incoming ``"00123"`` is then the same thing to a person but not
to the comparison. The same holds the other way round: an incoming NUMBER 123
against a text cell ``"00123"``. Appending would leave the manual cells on the
old row, so a key part that matches only once leading zeros are ignored, and
is a number in the file or in the given row, is ``register_layout`` and
nothing is produced (rows appended earlier in the same call count too). Two
TEXT keys that differ only in leading zeros stay two keys.

**Rows given** (:data:`MAX_ROWS_PER_CALL` at most) hold exactly
``cfg.columns``: text (at most :data:`MAX_TEXT_CHARS`, no control character
but line feed and tab), a whole number within Excel's precision, a finite
float, a boolean or ``None``. A refusal is ``invalid_rows`` naming the row's
position and the rule, never a value. They are checked before the file is
read. A column of ``cfg.identifier_columns`` holds a plain id: a string of 1
to :data:`MAX_IDENTIFIER_CHARS` characters, each a letter, digit, ``_``, ``.``
or ``-`` (ASCII; checked by set membership, no regular expression runs on what
the model sent); anything else, a number or null included, is
``invalid_rows``. Only rows SENT are checked: a value already in the file is
never validated again, so a file that holds another value in such a column
(written before the column was declared, or by a person) is not refused.
Text is always written as text: ``=SUM(...)`` or ``#N/A`` from the model or
from a manual cell stays text.

**Changed.** A matched row whose columns equal the given values (empty text
and ``None`` alike, a boolean never equal to a number) is left exactly as it
is, timestamp included. When no given row changes anything,
:attr:`Merged.changed` is false and :attr:`Merged.data` is the input itself:
the caller skips the write. ``now`` (timezone-aware) is the only source of
the timestamp, written as UTC to the second.

**Limits.** Reading: the guarded reader's caps
(:func:`agents.sharepoint_workbook.check_archive`: 20 MB file, 5,000 archive
members, 64 MB uncompressed, 16 MB per part read whole; ``too_large``), at
most :data:`MAX_SCANNED_ROWS` rows looked at, blank ones included, and
:data:`MAX_REGISTER_ROWS` data rows (``too_large``); not a workbook is
``not_a_workbook``. Writing: at most :data:`MAX_REGISTER_ROWS` data rows and
:data:`MAX_OUTPUT_BYTES` (Graph's simple upload; ``too_large``).
"""

from __future__ import annotations

import io
import json
import logging
import math
import string
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from agents.sharepoint_views import REVIEWED_AT_COLUMN, RegisterConfig

# The guarded archive and its part reader: private to the workbook reader,
# shared here so that the register is read under exactly the same caps.
from agents.sharepoint_workbook import (
    _MAIN,
    Refused,
    _Archive,
    _open,
    _rels,
    check_archive,
)

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_EXCEL_TEXT", "MAX_OUTPUT_BYTES", "MAX_REGISTER_ROWS", "MAX_ROWS_PER_CALL",
    "MAX_IDENTIFIER_CHARS", "MAX_SCANNED_ROWS", "MAX_TEXT_CHARS", "Merged", "header_of",
    "merge", "check_file",
    "LAYOUT_PROBLEMS", "layout_problem",
]

MAX_ROWS_PER_CALL = 200
MAX_REGISTER_ROWS = 10_000
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
# Rows looked at while reading, blank ones included. Every row is read (a
# gap is never taken for the end of the data), so this bounds the time.
MAX_SCANNED_ROWS = 100_000
MAX_TEXT_CHARS = 1000
MAX_IDENTIFIER_CHARS = 64
_IDENTIFIER_CHARS = frozenset(string.ascii_letters + string.digits + "_.-")
_IDENTIFIER_RULE = "must be an identifier (letters, digits, _ . -)"
MAX_EXCEL_TEXT = 32_767
# Excel stores a number as a double: a whole number beyond this changes.
MAX_EXACT_INT = 2 ** 53
TIMESTAMP_FORMAT = "yyyy-mm-dd hh:mm:ss"
_MAX_WIDTH = 60

_CONTENT = ("the register file holds something the app cannot carry over unchanged "
            "(another sheet, a formula, an error value, a cell note, a control "
            "character, a value outside the columns, a row without a key or a key twice)")
_ZEROS = ("a given key matches a register row only when leading zeros are ignored: "
          "that key part is a number in the file or in the given row")
_ZEROS_HINT = ("send key values as text exactly as the source gives them; if the file "
               "holds them as numbers, ask someone to store its key cells as text, with "
               "their leading zeros; nothing was written")
_CONTENT_HINT = "ask someone to correct the register file; nothing was written"
_TOO_LARGE = "the register would exceed what the app reads or writes"
_TOO_LARGE_HINT = "archive older rows into another file"
_GENERAL = "General"


@dataclass(frozen=True)
class Merged:
    """The result of :func:`merge`. ``added`` + ``updated`` is the number of
    rows given: ``updated`` counts every given row whose key was there,
    changed or not; ``total`` is the data rows of the register."""
    data: bytes
    added: int
    updated: int
    total: int
    changed: bool


@dataclass
class _Cell:
    value: Any
    number_format: str | None = None


def header_of(cfg: RegisterConfig) -> tuple[str, ...]:
    """The register's header row, in order."""
    return (*cfg.columns, REVIEWED_AT_COLUMN, *cfg.manual_columns)


def _layout(message: str, hint: str) -> Refused:
    return Refused("register_layout", message, hint)


_DONE = "; nothing was written"
# The kinds of a file that cannot be carried over, each a fixed message and a
# fixed hint (the hint of "note" names the first manual column, which is
# configuration): never a cell, a sheet name or anything else of the file.
LAYOUT_PROBLEMS: dict[str, tuple[str, str]] = {
    "header": ("the register's sheet or header row does not match the configuration",
               "the sheet must have the configured name and row 1 exactly the configured "
               "column names, in that order" + _DONE),
    "other_sheet": ("the register file has another sheet besides the register",
                    "move other sheets into a file of their own: the app keeps only the "
                    "register's sheet" + _DONE),
    "note": ("the register file holds an Excel note or comment", ""),
    "formula": ("a data cell of the register holds a formula or an Excel error value",
                "replace formulas and error values in the data rows by plain values" + _DONE),
    "key_empty": ("a row of the register has an empty key cell",
                  "fill in the key cells of every row, or delete the rows that have "
                  "none" + _DONE),
    "key_twice": ("two rows of the register have the same key",
                  "keep one row per key: merge the rows or delete one" + _DONE),
    "outside": ("the register holds a value outside its configured columns",
                "remove the values right of the last configured column" + _DONE),
    "text": ("a cell of the register holds text the app cannot write back (too long, "
             "or a control character)", "shorten or retype that text" + _DONE),
}


def layout_problem(kind: str, cfg: RegisterConfig | None = None) -> Refused:
    """The ``register_layout`` refusal of one kind of :data:`LAYOUT_PROBLEMS`
    (``cfg`` names the manual column in the hint of ``note``)."""
    message, hint = LAYOUT_PROBLEMS[kind]
    if kind == "note":
        where = (f"use the {json.dumps(cfg.manual_columns[0], ensure_ascii=False)} column, "
                 if cfg is not None and cfg.manual_columns else "write remarks into cells, ")
        hint = (f"{where}not Excel's own notes or comments; remove the notes and comments "
                "from the file" + _DONE)
    return Refused("register_layout", message, hint)


def _too_large() -> Refused:
    return Refused("too_large", _TOO_LARGE, _TOO_LARGE_HINT)


def _invalid(where: str, rule: str) -> Refused:
    return Refused("invalid_rows", f"{where}: {rule}",
                   "send each row once, with exactly the register's columns")


# --------------------------------------------------------------------------
# Values and keys
# --------------------------------------------------------------------------
def _key_text(value: Any) -> str:
    """A key part as it is compared: its writing, NFC, stripped, case-folded."""
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "TRUE" if value else "FALSE"
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        text = str(int(value))
    elif isinstance(value, datetime):
        text = value.isoformat()
    else:
        text = str(value)
    return unicodedata.normalize("NFC", text).strip().casefold()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _zeros_off(text: str) -> str:
    return text.lstrip("0") or "0"


class _LooseKeys:
    """The register's keys with every part's leading zeros ignored, each with
    which of its parts are numbers. A key that is not found exactly is a
    leading-zero clash when it equals one of them part by part, where a part
    may differ in leading zeros only if it is a number on either side."""

    def __init__(self) -> None:
        self._by: dict[tuple[str, ...], list[tuple[tuple[str, ...], tuple[bool, ...]]]] = {}

    def add(self, parts: tuple[str, ...], numeric: tuple[bool, ...]) -> None:
        loose = tuple(_zeros_off(p) for p in parts)
        self._by.setdefault(loose, []).append((parts, numeric))

    def clash(self, parts: tuple[str, ...], numeric: tuple[bool, ...]) -> bool:
        loose = tuple(_zeros_off(p) for p in parts)
        return any(all(a == b or n or m
                       for a, b, n, m in zip(parts, known, numeric, known_numeric))
                   for known, known_numeric in self._by.get(loose, ()))


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _text_ok(text: str) -> bool:
    for ch in text:
        if ch in "\n\t":
            continue
        if unicodedata.category(ch) in ("Cc", "Cs") or ch in "￾￿":
            return False
    return True


def _value_rule(value: Any) -> str | None:
    """Why a given value cannot be stored, or ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return None if abs(value) <= MAX_EXACT_INT else \
            "a whole number must be within Excel's precision"
    if isinstance(value, float):
        return None if math.isfinite(value) else "a number must be finite"
    if isinstance(value, str):
        if len(value) > MAX_TEXT_CHARS:
            return f"text may be at most {MAX_TEXT_CHARS} characters"
        if not _text_ok(value):
            return "text may hold no control characters but line feed and tab"
        return None
    return "must be text, a number, true, false or empty"


def _is_identifier(value: Any) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= MAX_IDENTIFIER_CHARS
            and all(ch in _IDENTIFIER_CHARS for ch in value))


def _stored(value: Any) -> Any:
    return None if value == "" and isinstance(value, str) else value


def _same(old: Any, new: Any) -> bool:
    old, new = _stored(old), _stored(new)
    if old is None or new is None:
        return old is None and new is None
    if isinstance(old, bool) or isinstance(new, bool):
        return isinstance(old, bool) and isinstance(new, bool) and old == new
    numbers = (int, float)
    if isinstance(old, numbers) and isinstance(new, numbers):
        return old == new
    return type(old) is type(new) and old == new


def _check_rows(cfg: RegisterConfig, rows: Any) -> list[tuple[tuple[str, ...], list[Any]]]:
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ROWS_PER_CALL:
        raise _invalid("rows", f"must be a list of 1 to {MAX_ROWS_PER_CALL} rows")
    expected = set(cfg.columns)
    seen: dict[tuple[str, ...], int] = {}
    out = []
    for i, given in enumerate(rows):
        at = f"rows[{i}]"
        if not isinstance(given, dict):
            raise _invalid(at, "must be an object")
        if set(given) != expected:
            raise _invalid(at, "must have exactly the register's columns, no other key")
        values = [given[c] for c in cfg.columns]
        for column, value in zip(cfg.columns, values):
            rule = _value_rule(value)
            if rule:
                raise _invalid(f'{at} column "{column}"', rule)
        for column in cfg.identifier_columns:
            if not _is_identifier(given[column]):
                raise _invalid(f'{at} column "{column}"', _IDENTIFIER_RULE)
        key = tuple(_key_text(given[c]) for c in cfg.key)
        for column, part in zip(cfg.key, key):
            if not part:
                raise _invalid(f'{at} column "{column}"', "a key column may not be empty")
        if key in seen:
            raise _invalid(at, f"repeats the key of rows[{seen[key]}]")
        seen[key] = i
        out.append((key, values))
    return out


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------
def _check_package(data: bytes, cfg: RegisterConfig) -> None:
    """Refuse what the read-only reader would not carry: cell notes (it does
    not read them) and any sheet besides the register (only one is written).
    The sheets are counted in the workbook part itself, whatever their kind,
    so a sheet kind openpyxl skips is counted too."""
    from openpyxl.xml.functions import fromstring

    try:
        with _Archive(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                low = name.lower()
                if low.startswith("xl/comments") or low.startswith("xl/threadedcomments"):
                    raise layout_problem("note", cfg)
            part = next((p for t, p in _rels(zf, "").values()
                         if t.endswith("/officeDocument")), "xl/workbook.xml")
            sheets = sum(1 for _ in fromstring(zf.read(part)).iter(f"{{{_MAIN}}}sheet"))
    except Refused:
        raise
    except Exception:  # noqa: BLE001 - a broken package is one code
        raise Refused("not_a_workbook", "the file is not an Excel workbook") from None
    if sheets != 1:
        raise layout_problem("other_sheet", cfg)


def _carried(cell: Any) -> _Cell:
    """A data cell of the file as it will be written back, or a refusal."""
    if getattr(cell, "data_type", "n") in ("f", "e"):
        raise layout_problem("formula")
    value = cell.value
    if isinstance(value, str) and (len(value) > MAX_EXCEL_TEXT
                                   or ILLEGAL_CHARACTERS_RE.search(value)):
        # A control character (``_x000B_`` in the part) cannot be written back.
        raise layout_problem("text")
    fmt = getattr(cell, "number_format", None)
    return _Cell(value, fmt if fmt and fmt != _GENERAL and value is not None else None)


def _header_ok(cells: tuple, header: tuple[str, ...]) -> bool:
    if len(cells) < len(header):
        return False
    for cell, name in zip(cells, header):
        # Exact strings only: a cell holding the number 123 is not the name "123".
        if getattr(cell, "data_type", "n") != "s" or not isinstance(cell.value, str) \
                or cell.value != name:
            return False
    return all(_empty(c.value) and getattr(c, "data_type", "n") not in ("f", "e")
               for c in cells[len(header):])


def _read(data: bytes, cfg: RegisterConfig) -> list[list[_Cell]]:
    check_archive(data)
    _check_package(data, cfg)
    header = header_of(cfg)
    width = len(header)
    key_at = [cfg.columns.index(k) for k in cfg.key]
    book = _open(data, data_only=False)
    try:
        if cfg.sheet not in book.sheetnames:
            raise layout_problem("header", cfg)
        if len(book.sheetnames) != 1:
            raise layout_problem("other_sheet", cfg)
        ws = book[cfg.sheet]
        ws.reset_dimensions()
        rows: list[list[_Cell]] = []
        keys: set[tuple[str, ...]] = set()
        has_header = False
        try:
            for index, cells in enumerate(ws.iter_rows(), start=1):
                if index > MAX_SCANNED_ROWS:
                    raise _too_large()
                cells = tuple(cells)
                blank = all(_empty(c.value) and getattr(c, "data_type", "n") != "e"
                            for c in cells)
                if index == 1:
                    if not blank:
                        if not _header_ok(cells, header):
                            raise layout_problem("header", cfg)
                        has_header = True
                    continue
                if blank:
                    continue
                if not has_header:
                    raise layout_problem("header", cfg)
                if any(not _empty(c.value) or getattr(c, "data_type", "n") in ("f", "e")
                       for c in cells[width:]):
                    raise layout_problem("outside", cfg)
                padded = list(cells[:width])
                row = [_carried(c) for c in padded] + [_Cell(None)] * (width - len(padded))
                key = tuple(_key_text(row[i].value) for i in key_at)
                if not all(key):
                    raise layout_problem("key_empty", cfg)
                if key in keys:
                    raise layout_problem("key_twice", cfg)
                keys.add(key)
                rows.append(row)
                if len(rows) > MAX_REGISTER_ROWS:
                    raise _too_large()
        except Refused:
            raise
        except Exception:  # noqa: BLE001 - a broken sheet part is one code
            raise Refused("not_a_workbook", "the file is not an Excel workbook") from None
        return rows
    finally:
        try:
            book.close()
        except Exception:  # noqa: BLE001 - closing a read-only book
            pass


def check_file(data: bytes, cfg: RegisterConfig) -> int:
    """The register file's data rows, after exactly the checks :func:`merge`
    makes of the file (both read it with :func:`_read`, so the two cannot
    disagree). Raises :class:`Refused` like :func:`merge`."""
    return len(_read(data, cfg))


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------
def _width(value: Any) -> int:
    if value is None:
        return 0
    text = value if isinstance(value, str) else str(value)
    return max((len(line) for line in text.split("\n")), default=0)


def _write(cfg: RegisterConfig, rows: list[list[_Cell]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    header = header_of(cfg)
    book = Workbook(write_only=True)
    ws = book.create_sheet(title=cfg.sheet)
    for col, name in enumerate(header):
        widest = max([len(name)] + [_width(r[col].value) for r in rows[:500]])
        ws.column_dimensions[get_column_letter(col + 1)].width = min(_MAX_WIDTH, widest + 2)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(header))}{len(rows) + 1}"
    bold = Font(bold=True)
    head = []
    for name in header:
        cell = WriteOnlyCell(ws, value=name)
        cell.data_type = "s"
        cell.font = bold
        head.append(cell)
    ws.append(head)
    for row in rows:
        out: list[Any] = []
        for item in row:
            if item.value is None:
                out.append(None)
                continue
            cell = WriteOnlyCell(ws, value=item.value)
            if isinstance(item.value, str):
                # openpyxl would write "=..." as a formula and "#N/A" as an error.
                cell.data_type = "s"
            if item.number_format:
                cell.number_format = item.number_format
            out.append(cell)
        ws.append(out)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


# --------------------------------------------------------------------------
# The merge
# --------------------------------------------------------------------------
def merge(data: bytes | None, cfg: RegisterConfig, rows: list[dict], now: datetime) -> Merged:
    """Merge ``rows`` into the register ``data`` (``None``: no file yet).

    Raises :class:`Refused` (``invalid_rows``, ``register_layout``,
    ``too_large``, ``not_a_workbook``, ``read_failed``) and ``ValueError``
    for a naive ``now``. See the module docstring for the rules."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    stamp = now.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
    given = _check_rows(cfg, rows)
    register = _read(data, cfg) if data is not None else []
    ncols = len(cfg.columns)
    key_at = [cfg.columns.index(k) for k in cfg.key]
    at = {tuple(_key_text(r[i].value) for i in key_at): n for n, r in enumerate(register)}
    loose = _LooseKeys()
    for r in register:
        loose.add(tuple(_key_text(r[i].value) for i in key_at),
                  tuple(_is_number(r[i].value) for i in key_at))
    added = updated = 0
    changed = False
    for key, values in given:
        new = [_Cell(_stored(v)) for v in values] + [_Cell(stamp, TIMESTAMP_FORMAT)]
        pos = at.get(key)
        if pos is None:
            numeric = tuple(_is_number(values[i]) for i in key_at)
            if loose.clash(key, numeric):
                raise _layout(_ZEROS, _ZEROS_HINT)
            loose.add(key, numeric)
            register.append(new + [_Cell(None) for _ in cfg.manual_columns])
            at[key] = len(register) - 1
            added += 1
            changed = True
            continue
        updated += 1
        old = register[pos]
        if all(_same(old[i].value, v) for i, v in enumerate(values)):
            continue
        # The manual cells are the old row's own objects: value and format.
        register[pos] = new + old[ncols + 1:]
        changed = True
    if len(register) > MAX_REGISTER_ROWS:
        raise _too_large()
    if not changed:
        assert data is not None  # without a file every given row is added
        return Merged(data, added, updated, len(register), False)
    try:
        out = _write(cfg, register)
    except Exception as exc:  # noqa: BLE001 - only Refused leaves merge()
        # The given values are checked; what openpyxl can still refuse came
        # from the file. A programming error would end here too: the class
        # goes to the log (never the text, which may quote a cell).
        logger.warning("sharepoint register: writing the merged workbook failed (%s)",
                       type(exc).__name__)
        raise _layout(_CONTENT, _CONTENT_HINT) from None
    if len(out) > MAX_OUTPUT_BYTES:
        raise _too_large()
    return Merged(out, added, updated, len(register), True)
