"""The config of a ``builtin:sharepoint`` entry: the pinned file and its views.

An admin pins ONE workbook (``site``, ``library``, ``path``) and declares named
views of it; an agent can only name a view. An entry may instead (or as well)
name an ``upload_folder`` below the library root, with the switch
``allow_upload``: ``path`` and ``views`` come together or not at all, and an
entry has a workbook, an upload folder or both. With ``allow_upload`` an entry
may also name a ``documents_folder`` (where stored supplier documents go in
place of the upload folder) and a ``register``: one workbook the app keeps up
to date, with its sheet, columns, key columns and the columns people fill in
by hand (:func:`register_config`). This module is the one reading
of that config: the save-time gate (``agents.admin``), storage (``agents.db``)
and the toolset (``agents.sharepoint_tools``) all go through
:func:`check_entry` (:func:`check_pins`, :func:`parse_views`,
:func:`upload_config`, :func:`register_config`, :func:`documents_folder_of`),
so none of them can accept what another refuses.

Two kinds of view:

* ``table`` -- an Excel table by name, and the columns of it that may be
  returned (``columns``). Nothing else of the table reaches the model.
* ``calendar`` -- a grid with one column per day: ``date_row`` holds the
  dates from ``first_date_column`` on, the rows from ``first_row`` on hold one
  line per member, described by the ``labels`` columns (``member`` required,
  ``team`` and ``kind`` optional). ``sheet`` may contain ``{year}``.
  A view with a ``kind`` label pins the kinds of row it reads in ``kinds``:
  the kind cell is text somebody typed into the sheet, and only a row whose
  kind is listed is read (the others are counted, their text goes nowhere).
  ``codes`` maps what a cell holds to the status the model gets; a value that
  is not listed never passes (see :mod:`agents.sharepoint_workbook`).
  ``stop_at`` ends the rows at a label, ``lookup`` adds pinned columns of a
  table view by member, ``conflict`` compares two kinds of row of one member.

Unknown keys are refused, not dropped: a typo in ``codes`` or ``stop_at``
would otherwise be a view that silently reads something else. A refusal names
the field and the rule, never a value; a view name is repeated only once it
has passed :data:`VIEW_NAME_RE`. No imports beyond the standard library.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "REVIEWED_AT_COLUMN", "CalendarView", "Conflict", "Lookup", "RegisterConfig",
    "TableView", "ViewConfigError", "check_entry", "check_pins", "clean_views",
    "column_index", "documents_folder_of", "parse_views", "register_config",
    "register_stored", "site_host", "upload_config", "views_config",
]

MAX_VIEWS = 10
MAX_COLUMNS = 50
MAX_CODES = 100
MAX_KINDS = 10
MAX_KIND_CHARS = 60
MAX_ROW = 1_048_576
MAX_COLUMN = 16_384
MAX_PATH_CHARS = 400
MAX_REGISTER_COLUMNS = 30
MAX_MANUAL_COLUMNS = 10
MAX_REGISTER_KEY = 3
MAX_IDENTIFIER_COLUMNS = 5
MAX_COLUMN_NAME_CHARS = 60
MAX_SHEET_CHARS = 31  # Excel's own limit on a sheet name
# The column the app itself writes into every register row; no configured
# column may take its name, in any case.
REVIEWED_AT_COLUMN = "Reviewed at (UTC)"

VIEW_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
# What a status may look like. The vocabulary is the admin's (``unavailable``,
# ``half_day``, a guard group), so only the form is fixed.
STATUS_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
# What the tool itself reports for a value outside ``codes``.
RESERVED_STATUSES = frozenset({"unmapped"})
LABEL_KEYS = ("member", "team", "kind")
# The keys of a run as ``read_calendar`` returns it. A ``lookup`` adds its
# columns to that same object, so it must not add one of these names.
RUN_KEYS = ("member", "team", "kind", "status", "from", "to")

_COLUMN_RE = re.compile(r"[A-Z]{1,3}")
_TABLE_RE = re.compile(r"[A-Za-z_\\][A-Za-z0-9_.\\]{0,254}")
_SITE_RE = re.compile(
    r"([a-z0-9][a-z0-9-]{0,62}\.sharepoint\.com):((?:/[A-Za-z0-9._-]{1,128}){1,4})"
)
_SHEET_FORBIDDEN = frozenset("[]:*?/\\")
_PATH_FORBIDDEN = frozenset('\\%?#:*"<>|')
_YEAR = "{year}"


class ViewConfigError(ValueError):
    """A ``builtin:sharepoint`` config that is refused. The text names the
    field and the rule, never the value."""


@dataclass(frozen=True)
class TableView:
    name: str
    table: str
    columns: tuple[str, ...]
    kind: str = "table"


@dataclass(frozen=True)
class Lookup:
    view: str
    on: str
    add: tuple[str, ...]


@dataclass(frozen=True)
class Conflict:
    kind: str
    against: str
    when: tuple[str, ...]


@dataclass(frozen=True)
class CalendarView:
    name: str
    sheet: str
    date_row: int
    first_row: int
    first_date_column: str
    labels: dict[str, str] = field(default_factory=dict)
    codes: dict[str, str] = field(default_factory=dict)
    stop_at: str | None = None
    lookup: Lookup | None = None
    conflict: Conflict | None = None
    # The kinds of row this view reads; empty when there is no kind label.
    kinds: tuple[str, ...] = ()
    kind: str = "calendar"


@dataclass(frozen=True)
class RegisterConfig:
    """The register of an entry: one workbook the app reads, merges and
    writes back. ``key`` names the columns that identify a row (a subset of
    ``columns``); ``manual_columns`` are filled in by people and only ever
    copied from the old row; ``identifier_columns`` (a subset of ``columns``,
    empty by default) hold plain ids only, checked on every row sent. All of
    it is configuration, never a tool argument."""
    path: str
    sheet: str
    key: tuple[str, ...]
    columns: tuple[str, ...]
    manual_columns: tuple[str, ...]
    identifier_columns: tuple[str, ...] = ()


def column_index(letters: str) -> int:
    """``A`` -> 1, ``XFD`` -> 16384."""
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


def _text(value: Any, where: str, limit: int) -> str:
    """A one-line string of 1 to ``limit`` characters, NFC, trimmed."""
    if not isinstance(value, str):
        raise ViewConfigError(f"{where}: must be a string")
    text = unicodedata.normalize("NFC", value).strip()
    if not text or len(text) > limit:
        raise ViewConfigError(f"{where}: must be 1 to {limit} characters")
    # Category C is every control and format character; the line and paragraph
    # separators (U+2028, U+2029) are category Z and end a line just the same.
    if any(unicodedata.category(ch).startswith("C")
           or unicodedata.category(ch) in ("Zl", "Zp") for ch in text):
        raise ViewConfigError(
            f"{where}: must be one line without control characters"
        )
    return text


def _exact(value: Any, where: str, limit: int) -> str:
    """:func:`_text` for a value the caller stores as it was given: refused
    unless it already is the checked form. ``check_pins`` returns nothing, so
    a pin that was only valid after trimming or composing would be stored and
    sent in the form that was never checked."""
    text = _text(value, where, limit)
    if text != value:
        raise ViewConfigError(
            f"{where}: must have no leading or trailing whitespace and use "
            "composed (NFC) characters"
        )
    return text


def _texts(value: Any, where: str, limit: int, each: int = 255) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > limit:
        raise ViewConfigError(f"{where}: must be a list of 1 to {limit} strings")
    out = tuple(_text(v, where, each) for v in value)
    if len(set(out)) != len(out):
        raise ViewConfigError(f"{where}: must not repeat a value")
    return out


def _column(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _COLUMN_RE.fullmatch(value) \
            or column_index(value) > MAX_COLUMN:
        raise ViewConfigError(f"{where}: must be a column letter from A to XFD")
    return value


def _row(value: Any, where: str) -> int:
    # `type(...) is int`: True is an int for isinstance, and is not a row.
    if type(value) is not int or not 1 <= value <= MAX_ROW:
        raise ViewConfigError(f"{where}: must be a row number from 1 to {MAX_ROW}")
    return value


def _only(raw: dict[str, Any], allowed: tuple[str, ...], where: str) -> None:
    if any(k not in allowed for k in raw):
        raise ViewConfigError(f"{where}: unknown key (allowed: {', '.join(allowed)})")


def _table(name: str, raw: dict[str, Any]) -> TableView:
    where = f"oauth.views.{name}"
    _only(raw, ("kind", "table", "columns"), where)
    table = raw.get("table")
    if not isinstance(table, str) or not _TABLE_RE.fullmatch(table):
        raise ViewConfigError(f"{where}.table: must be the name of an Excel table")
    return TableView(name, table, _texts(raw.get("columns"), f"{where}.columns", MAX_COLUMNS))


def _calendar(name: str, raw: dict[str, Any]) -> CalendarView:
    where = f"oauth.views.{name}"
    _only(raw, ("kind", "sheet", "date_row", "first_row", "first_date_column",
                "labels", "kinds", "stop_at", "codes", "lookup", "conflict"), where)
    sheet = _text(raw.get("sheet"), f"{where}.sheet", 64)
    plain = sheet.replace(_YEAR, "", 1)
    if "{" in plain or "}" in plain or _SHEET_FORBIDDEN & set(plain) \
            or len(sheet.replace(_YEAR, "0000")) > 31:
        raise ViewConfigError(
            f"{where}.sheet: must be a sheet name of at most 31 characters, "
            "with {year} at most once"
        )
    date_row = _row(raw.get("date_row"), f"{where}.date_row")
    first_row = _row(raw.get("first_row"), f"{where}.first_row")
    if first_row <= date_row:
        raise ViewConfigError(f"{where}.first_row: must be below date_row")
    first_col = _column(raw.get("first_date_column"), f"{where}.first_date_column")

    labels_raw = raw.get("labels")
    if not isinstance(labels_raw, dict) or "member" not in labels_raw:
        raise ViewConfigError(f"{where}.labels: must be an object with a member column")
    _only(labels_raw, LABEL_KEYS, f"{where}.labels")
    labels = {k: _column(labels_raw[k], f"{where}.labels.{k}")
              for k in LABEL_KEYS if k in labels_raw}
    if len(set(labels.values())) != len(labels):
        raise ViewConfigError(f"{where}.labels: two labels must not share a column")
    if any(column_index(c) >= column_index(first_col) for c in labels.values()):
        raise ViewConfigError(f"{where}.labels: must be left of first_date_column")

    # The kind of a row is cell text: it is read only when it is one of
    # these, so a view with a kind label must pin them, and a view without
    # one has nothing they could apply to.
    kinds: tuple[str, ...] = ()
    if "kind" in labels:
        kinds = _texts(raw.get("kinds"), f"{where}.kinds", MAX_KINDS, each=MAX_KIND_CHARS)
    elif "kinds" in raw:
        raise ViewConfigError(f"{where}.kinds: is only allowed with labels.kind")

    codes_raw = raw.get("codes")
    if not isinstance(codes_raw, dict) or not codes_raw or len(codes_raw) > MAX_CODES:
        raise ViewConfigError(f"{where}.codes: must be an object of 1 to {MAX_CODES} codes")
    codes: dict[str, str] = {}
    for code, status in codes_raw.items():
        key = _text(code, f"{where}.codes", 16)
        if not isinstance(status, str) or not STATUS_RE.fullmatch(status) \
                or status in RESERVED_STATUSES:
            raise ViewConfigError(
                f"{where}.codes: a status must be 1 to 32 letters, digits or '_', "
                "starting with a letter, and not 'unmapped'"
            )
        if key in codes:
            raise ViewConfigError(f"{where}.codes: must not repeat a code")
        codes[key] = status

    stop_at = None
    if raw.get("stop_at") is not None:
        stop_at = _text(raw["stop_at"], f"{where}.stop_at", 64)

    lookup = None
    if raw.get("lookup") is not None:
        lk = raw["lookup"]
        if not isinstance(lk, dict):
            raise ViewConfigError(f"{where}.lookup: must be an object")
        _only(lk, ("view", "on", "add"), f"{where}.lookup")
        target = lk.get("view")
        if not isinstance(target, str) or not VIEW_NAME_RE.fullmatch(target):
            raise ViewConfigError(f"{where}.lookup.view: must name a table view")
        add = _texts(lk.get("add"), f"{where}.lookup.add", 10)
        if any(column.casefold() in RUN_KEYS for column in add):
            raise ViewConfigError(
                f"{where}.lookup.add: must not add a column named like a run field "
                f"({', '.join(RUN_KEYS)})"
            )
        lookup = Lookup(target, _text(lk.get("on"), f"{where}.lookup.on", 255), add)

    conflict = None
    if raw.get("conflict") is not None:
        cf = raw["conflict"]
        if not isinstance(cf, dict):
            raise ViewConfigError(f"{where}.conflict: must be an object")
        _only(cf, ("kind", "against", "when"), f"{where}.conflict")
        if "kind" not in labels:
            raise ViewConfigError(f"{where}.conflict: needs labels.kind")
        when = _texts(cf.get("when"), f"{where}.conflict.when", 20, each=32)
        if any(w not in codes.values() for w in when):
            raise ViewConfigError(f"{where}.conflict.when: must list statuses of codes")
        conflict = Conflict(_text(cf.get("kind"), f"{where}.conflict.kind", 64),
                            _text(cf.get("against"), f"{where}.conflict.against", 64), when)
        if conflict.kind.casefold() == conflict.against.casefold():
            raise ViewConfigError(f"{where}.conflict: kind and against must differ")
        for key, value in (("kind", conflict.kind), ("against", conflict.against)):
            if value not in kinds:
                raise ViewConfigError(f"{where}.conflict.{key}: must be one of kinds")

    return CalendarView(name, sheet, date_row, first_row, first_col, labels, codes,
                        stop_at, lookup, conflict, kinds)


def parse_views(raw: Any) -> dict[str, TableView | CalendarView]:
    """The views of an entry, validated. Raises :class:`ViewConfigError`."""
    if not isinstance(raw, dict) or not raw or len(raw) > MAX_VIEWS:
        raise ViewConfigError(f"oauth.views: must be an object of 1 to {MAX_VIEWS} views")
    views: dict[str, TableView | CalendarView] = {}
    for name, body in raw.items():
        if not isinstance(name, str) or not VIEW_NAME_RE.fullmatch(name):
            raise ViewConfigError(
                "oauth.views: a view name must be 1 to 32 lower-case letters, digits "
                "or '_', starting with a letter"
            )
        if not isinstance(body, dict):
            raise ViewConfigError(f"oauth.views.{name}: must be an object")
        kind = body.get("kind")
        if kind == "table":
            views[name] = _table(name, body)
        elif kind == "calendar":
            views[name] = _calendar(name, body)
        else:
            raise ViewConfigError(f"oauth.views.{name}.kind: must be table or calendar")
    for view in views.values():
        if isinstance(view, CalendarView) and view.lookup is not None:
            where = f"oauth.views.{view.name}.lookup"
            target = views.get(view.lookup.view)
            if not isinstance(target, TableView):
                raise ViewConfigError(f"{where}.view: must name a table view")
            if view.lookup.on not in target.columns \
                    or any(c not in target.columns for c in view.lookup.add):
                raise ViewConfigError(
                    f"{where}: on and add must be columns of that table view"
                )
    return views


def views_config(views: dict[str, TableView | CalendarView]) -> dict[str, Any]:
    """The JSON form of validated views: what is stored and exported."""
    out: dict[str, Any] = {}
    for name, view in views.items():
        if isinstance(view, TableView):
            out[name] = {"kind": "table", "table": view.table, "columns": list(view.columns)}
            continue
        body: dict[str, Any] = {
            "kind": "calendar", "sheet": view.sheet, "date_row": view.date_row,
            "first_row": view.first_row, "first_date_column": view.first_date_column,
            "labels": dict(view.labels), "codes": dict(view.codes),
        }
        if view.kinds:
            body["kinds"] = list(view.kinds)
        if view.stop_at is not None:
            body["stop_at"] = view.stop_at
        if view.lookup is not None:
            body["lookup"] = {"view": view.lookup.view, "on": view.lookup.on,
                              "add": list(view.lookup.add)}
        if view.conflict is not None:
            body["conflict"] = {"kind": view.conflict.kind, "against": view.conflict.against,
                                "when": list(view.conflict.when)}
        out[name] = body
    return out


def clean_views(raw: Any) -> dict[str, Any]:
    """``raw`` validated and in its stored form."""
    return views_config(parse_views(raw))


def site_host(site: str) -> str:
    """The SharePoint host of a checked ``site`` pin."""
    return site.split(":", 1)[0]


_PATH_RULE = (
    "must be the path of an .xlsx file below the library root, "
    "without \\ % ? # : * \" < > |"
)
_FOLDER_RULE = (
    "must be the path of a folder below the library root, "
    "without \\ % ? # : * \" < > |, not ending in .xlsx"
)


def _below_root(value: Any, where: str, rule: str) -> str:
    """A path below the library root, in its exact checked form
    (:func:`_exact`). The characters refused are those a rebuilt URL would
    read as something else (``agents.destination_auth`` rebuilds the URL
    from the decoded path); an empty, ``.`` or ``..`` part, or one with edge
    whitespace, is refused too, with ``rule`` as the text."""
    path = _exact(value, where, MAX_PATH_CHARS)
    if _PATH_FORBIDDEN & set(path) \
            or any(p.strip() != p or p in ("", ".", "..") for p in path.split("/")):
        raise ViewConfigError(f"{where}: {rule}")
    return path


def check_pins(cfg: dict[str, Any]) -> None:
    """``site``, ``library`` and, when it is there, ``path`` of an entry.
    Raises :class:`ViewConfigError`.

    ``site`` is ``<tenant>.sharepoint.com:/sites/<site>``: the host is also
    the only one a download may come from. ``path`` is an ``.xlsx`` file
    below the library root (:func:`_below_root`). Whether an entry needs a
    ``path`` at all is :func:`check_entry`'s question.

    Nothing is returned, so the caller stores the values as they were given:
    a pin is accepted only in exactly the form that was checked (no edge
    whitespace, one line, NFC), never after a silent repair.
    """
    if not isinstance(cfg, dict):
        raise ViewConfigError("oauth: must be an object")
    site = cfg.get("site")
    match = _SITE_RE.fullmatch(site) if isinstance(site, str) else None
    if match is None or any(set(part) == {"."} for part in match.group(2).split("/") if part):
        raise ViewConfigError(
            "oauth.site: must be <tenant>.sharepoint.com:/sites/<site> "
            "(lower-case host, the site's server-relative path)"
        )
    library = _exact(cfg.get("library"), "oauth.library", 128)
    if "/" in library or "\\" in library:
        raise ViewConfigError("oauth.library: must be the name of a document library")
    if cfg.get("path") is None:
        return
    path = _below_root(cfg.get("path"), "oauth.path", _PATH_RULE)
    if not path.lower().endswith(".xlsx"):
        raise ViewConfigError(f"oauth.path: {_PATH_RULE}")


def upload_config(cfg: dict[str, Any]) -> tuple[str | None, bool]:
    """``(upload_folder, allow_upload)`` of an entry. Raises
    :class:`ViewConfigError`.

    ``upload_folder`` is a folder below the library root, checked like
    ``path`` (:func:`_below_root`) and returned exactly as given; a name that
    ends in ``.xlsx`` is refused, as it reads as the workbook rather than a
    folder. ``allow_upload`` is a JSON boolean, and ``true`` needs the
    folder: a switch that opens nothing would read as if it did.
    """
    if not isinstance(cfg, dict):
        raise ViewConfigError("oauth: must be an object")
    folder = cfg.get("upload_folder")
    if folder is not None:
        folder = _below_root(folder, "oauth.upload_folder", _FOLDER_RULE)
        if folder.lower().endswith(".xlsx"):
            raise ViewConfigError(f"oauth.upload_folder: {_FOLDER_RULE}")
    allow = cfg.get("allow_upload")
    if allow is not None and type(allow) is not bool:
        raise ViewConfigError("oauth.allow_upload: must be true or false")
    if allow is True and folder is None:
        raise ViewConfigError("oauth.allow_upload: requires oauth.upload_folder")
    return folder, allow is True


def check_entry(cfg: dict[str, Any]) -> dict[str, TableView | CalendarView] | None:
    """The whole ``oauth`` block of an entry: the pins, the workbook, the
    upload folder, the documents folder and the register. Returns the
    parsed views, or ``None`` for an entry without a workbook. Raises
    :class:`ViewConfigError`.

    ``path`` and ``views`` come together (a workbook) or not at all; an entry
    has a workbook, an ``upload_folder`` or both. The gate, storage and the
    toolset build all call this, so none accepts what another refuses.
    """
    check_pins(cfg)
    has_path = cfg.get("path") is not None
    has_views = cfg.get("views") is not None
    if has_path and not has_views:
        raise ViewConfigError("oauth.views: required with oauth.path")
    if has_views and not has_path:
        raise ViewConfigError("oauth.path: required with oauth.views")
    views = parse_views(cfg["views"]) if has_views else None
    folder, _allow = upload_config(cfg)
    if views is None and folder is None:
        raise ViewConfigError("oauth: needs a workbook (path and views) or an upload_folder")
    documents_folder_of(cfg)
    register_config(cfg)
    return views


_REGISTER_KEYS = ("path", "sheet", "key", "columns", "manual_columns",
                  "identifier_columns")
# Excel refuses these in a sheet name, and a name that starts or ends with an
# apostrophe; "History" is reserved by Excel (shared-workbook change log).
_SHEET_RULE = (
    f"must be an Excel sheet name: 1 to {MAX_SHEET_CHARS} characters, without "
    "[ ] : * ? / \\, not starting or ending with ', not History"
)


def _needs_upload(cfg: dict[str, Any], where: str) -> None:
    # Both keys only say where an upload goes: without the switch they would
    # read as if they opened something.
    if cfg.get("allow_upload") is not True:
        raise ViewConfigError(f"{where}: requires oauth.allow_upload")


def _sheet(value: Any, where: str) -> str:
    try:
        sheet = _exact(value, where, MAX_SHEET_CHARS)
    except ViewConfigError:
        raise ViewConfigError(f"{where}: {_SHEET_RULE}") from None
    if _SHEET_FORBIDDEN & set(sheet) or sheet[0] == "'" or sheet[-1] == "'" \
            or sheet.casefold() == "history":
        raise ViewConfigError(f"{where}: {_SHEET_RULE}")
    return sheet


def _names(value: Any, where: str, low: int, high: int, seen: set[str]) -> tuple[str, ...]:
    """A list of ``low`` to ``high`` column names, each in its exact checked
    form (:func:`_exact`), none repeated (case-folded) across every list that
    shares ``seen``, none the app's own :data:`REVIEWED_AT_COLUMN`. A
    refusal names the position, never the name."""
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise ViewConfigError(f"{where}: must be a list of {low} to {high} column names")
    out = []
    for i, item in enumerate(value):
        at = f"{where}[{i}]"
        name = _exact(item, at, MAX_COLUMN_NAME_CHARS)
        folded = name.casefold()
        if folded == REVIEWED_AT_COLUMN.casefold():
            raise ViewConfigError(f"{at}: is the column the app writes itself")
        if folded in seen:
            raise ViewConfigError(f"{at}: repeats a column name (case is ignored)")
        seen.add(folded)
        out.append(name)
    return tuple(out)


def register_config(cfg: dict[str, Any]) -> RegisterConfig | None:
    """The ``register`` of an entry, or ``None`` when it has none. Raises
    :class:`ViewConfigError`.

    ``path`` is an ``.xlsx`` below the library root, the rule of
    ``oauth.path``, and never that workbook itself (compared case-folded, as
    SharePoint compares paths): the register is rewritten whole, which would
    break the views read from it; ``sheet`` a name Excel accepts; ``columns`` 1 to 30 and
    ``manual_columns`` (optional) at most 10 names, distinct over both lists
    whatever their case, one line, NFC, no edge whitespace, at most 60
    characters each; ``key`` 1 to 3 distinct names out of ``columns`` (a
    manual column is no key: the model never sees it);
    ``identifier_columns`` (optional; absent, ``null`` or ``[]`` = none) 1 to
    5 distinct names out of ``columns``, whose values a row sent must hold as
    plain ids (``sharepoint_register_book``). Every value is taken
    exactly as given, never repaired; unknown keys are refused. Needs
    ``allow_upload: true``: the register is written. That switch in turn
    needs an ``upload_folder`` (:func:`upload_config`), so an entry with a
    register always has one, and it stays where stored documents go unless
    a ``documents_folder`` is set.
    """
    if not isinstance(cfg, dict):
        raise ViewConfigError("oauth: must be an object")
    raw = cfg.get("register")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ViewConfigError("oauth.register: must be an object")
    _needs_upload(cfg, "oauth.register")
    _only(raw, _REGISTER_KEYS, "oauth.register")
    path = _below_root(raw.get("path"), "oauth.register.path", _PATH_RULE)
    if not path.lower().endswith(".xlsx"):
        raise ViewConfigError(f"oauth.register.path: {_PATH_RULE}")
    workbook = cfg.get("path")
    if isinstance(workbook, str) and workbook.casefold() == path.casefold():
        raise ViewConfigError("oauth.register.path: must not be the workbook in oauth.path")
    sheet = _sheet(raw.get("sheet"), "oauth.register.sheet")
    seen: set[str] = set()
    columns = _names(raw.get("columns"), "oauth.register.columns", 1,
                     MAX_REGISTER_COLUMNS, seen)
    manual_raw = raw.get("manual_columns")
    manual = () if manual_raw is None or manual_raw == [] else _names(
        manual_raw, "oauth.register.manual_columns", 1, MAX_MANUAL_COLUMNS, seen)
    key_raw = raw.get("key")
    if not isinstance(key_raw, list) or not 1 <= len(key_raw) <= MAX_REGISTER_KEY:
        raise ViewConfigError(
            f"oauth.register.key: must be a list of 1 to {MAX_REGISTER_KEY} column names"
        )
    key: list[str] = []
    for i, name in enumerate(key_raw):
        if not isinstance(name, str) or name not in columns or name in key:
            raise ViewConfigError(
                f"oauth.register.key[{i}]: must name a column of oauth.register.columns, "
                "once"
            )
        key.append(name)
    ids = _subset(raw.get("identifier_columns"), columns,
                  "oauth.register.identifier_columns", MAX_IDENTIFIER_COLUMNS)
    return RegisterConfig(path, sheet, tuple(key), columns, manual, ids)


def _subset(value: Any, columns: tuple[str, ...], where: str, high: int) -> tuple[str, ...]:
    """An optional list of 1 to ``high`` distinct names out of ``columns``
    (exact, so never a manual column); absent, ``null`` or ``[]`` is none. A
    refusal names the position, never the name."""
    if value is None or value == []:
        return ()
    if not isinstance(value, list) or len(value) > high:
        raise ViewConfigError(f"{where}: must be a list of at most {high} column names")
    out: list[str] = []
    for i, name in enumerate(value):
        if not isinstance(name, str) or name not in columns or name in out:
            raise ViewConfigError(
                f"{where}[{i}]: must name a column of oauth.register.columns, once"
            )
        out.append(name)
    return tuple(out)


def register_stored(register: RegisterConfig) -> dict[str, Any]:
    """The stored (plain JSON) form of a checked register; no
    ``manual_columns`` or ``identifier_columns`` when there are none."""
    out: dict[str, Any] = {
        "path": register.path,
        "sheet": register.sheet,
        "key": list(register.key),
        "columns": list(register.columns),
    }
    if register.manual_columns:
        out["manual_columns"] = list(register.manual_columns)
    if register.identifier_columns:
        out["identifier_columns"] = list(register.identifier_columns)
    return out


def documents_folder_of(cfg: dict[str, Any]) -> str | None:
    """The ``documents_folder`` of an entry exactly as given, or ``None``
    when it has none (stored documents then go to the ``upload_folder``).
    Raises :class:`ViewConfigError`. Checked like ``upload_folder`` and
    needs ``allow_upload: true``, which in turn needs an ``upload_folder``
    (:func:`upload_config`): an entry with a documents folder always has an
    upload folder too, and without a documents folder the upload folder is
    where stored documents go."""
    if not isinstance(cfg, dict):
        raise ViewConfigError("oauth: must be an object")
    folder = cfg.get("documents_folder")
    if folder is None:
        return None
    folder = _below_root(folder, "oauth.documents_folder", _FOLDER_RULE)
    if folder.lower().endswith(".xlsx"):
        raise ViewConfigError(f"oauth.documents_folder: {_FOLDER_RULE}")
    _needs_upload(cfg, "oauth.documents_folder")
    return folder
