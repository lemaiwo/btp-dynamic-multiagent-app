"""Layout version 2 of a saved dashboard (design 2026-12-27, local).

A saved dashboard is a **layout** (this module), a **data contract** (a
schema of ``agents/json_schema_subset.py``) and **snapshots** (data an agent
handed in against it). A widget holds no data: it names it with a binding
(``agents/json_paths.py``) into the snapshot (``Path``) or into one item of
the list it draws (``ItemPath``).

``validate_layout``: first the shape (pydantic, ``extra="forbid"``, strict;
the text rules of ``agents/webchat/dashboard.py``), then every binding
against the contract: the path must ``walk`` to a node that holds what the
widget draws (an untyped node says nothing and is refused). A refusal is one
fixed text ``<place>: <rule>`` that never quotes what was sent (a title, a
path, a key name, a tag, a value): a place part that is no field name ends
the place there.

``read_layout`` reads a STORED row: the shell strictly, each widget alone; a
widget that no longer passes becomes ``unsupported``. ``convert_v1`` turns a
chat dashboard (v1, data inline) into a layout, a contract and first data.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Callable, Literal, Union

from annotated_types import Len
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    Strict,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from agents.json_paths import INVALID_PATH, parse_binding
from agents.json_schema_subset import check_contract, types_of, validate, walk
from agents.text_units import cut_utf16, utf16_units
from agents.webchat import dashboard as v1
from agents.webchat.dashboard import (
    RULE_PIE_ONE,
    RULE_SCATTER_ONE,
    RULE_STACKED,
    Size,
    _no_constant,
    _rule,
    _text,
)

VERSION = 2
MAX_WIDGETS = 12
MAX_TITLE_UNITS = 120
MAX_DESCRIPTION_UNITS = 300
MAX_COLUMNS = 20
MAX_SERIES = 8
MAX_EXPAND = 10
MAX_TAG_COLORS = 20
MAX_TEXT_CHARS = 2_000

WIDGET_TYPES = ("kpi", "table", "bar", "line", "area", "pie", "scatter",
                "list", "agenda", "text")
UNSUPPORTED = "unsupported"
ID_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")

RULE_ID = "not a widget id"
RULE_ID_TWICE = "names a widget id twice"
RULE_VALUE_OR_TEXT = "give value or text, not both"
NOT_IN_CONTRACT = "not in the data contract"
NEEDS_OBJECTS = "must be a list of objects in the data contract"
NEEDS_VALUE = "must be a value in the data contract"
NEEDS_NUMBER = "must be a number in the data contract"
NEEDS_TEXT = "must be a text in the data contract"
NEEDS_NUMBERS = "must be a list of numbers in the data contract"


class LayoutError(ValueError):
    """A refused layout; the message is one fixed text ``<place>: <rule>``."""


# ---------------------------------------------------------------------------
# Field types
# ---------------------------------------------------------------------------
def _widget_id(value: str) -> str:
    if ID_RE.fullmatch(value) is None:
        raise _rule(RULE_ID)
    return value


def _binding(value: str) -> str:
    try:
        parse_binding(value)
    except ValueError:
        raise _rule(INVALID_PATH) from None
    return value


def _units(limit: int) -> AfterValidator:
    """A length in UTF-16 units: the shell's title and description are
    stored in ``String`` columns, which HANA counts that way."""

    def check(value: str) -> str:
        if utf16_units(value) > limit:
            raise _rule(f"at most {limit} characters")
        return value

    return AfterValidator(check)


WidgetId = Annotated[str, Strict(), AfterValidator(_widget_id)]
Binding = Annotated[str, Strict(), AfterValidator(_binding)]
Title = _text(v1.MAX_WIDGET_TITLE_CHARS, required=True)
Label = _text(120, required=True)
ShellTitle = Annotated[_text(MAX_TITLE_UNITS, required=True), _units(MAX_TITLE_UNITS)]
ShellDescription = Annotated[_text(MAX_DESCRIPTION_UNITS), _units(MAX_DESCRIPTION_UNITS)]
Unit = _text(v1.MAX_UNIT_CHARS)
Note = _text(v1.MAX_NOTE_CHARS, lines=True)
TagKey = _text(40, required=True)
Format = Literal["number", "percent", "currency", "hours", "date", "datetime", "time", "text"]
Colour = Literal["green", "red", "orange", "blue", "yellow", "grey"]
TagColors = Annotated[dict[TagKey, Colour], Field(max_length=MAX_TAG_COLORS)]  # type: ignore[valid-type]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Labelled(_Strict):
    label: Label  # type: ignore[valid-type]
    path: Binding


class Column(Labelled):
    format: Format = "text"


class _Common(_Strict):
    id: WidgetId
    title: Title  # type: ignore[valid-type]
    size: Size = 1
    hidden: Annotated[bool, Strict()] = False
    note: Note | None = None  # type: ignore[valid-type]


class KpiWidget(_Common):
    type: Literal["kpi"]
    value: Binding
    format: Format = "number"
    unit: Unit | None = None  # type: ignore[valid-type]
    delta: Binding | None = None
    delta_label: _text(v1.MAX_DELTA_LABEL_CHARS) | None = None  # type: ignore[valid-type]
    better: Literal["higher", "lower"] | None = None
    trend: Binding | None = None


class TableWidget(_Common):
    type: Literal["table"]
    items: Binding
    columns: Annotated[list[Column], Len(1, MAX_COLUMNS)]


class ChartWidget(_Common):
    type: Literal["bar", "line", "area", "pie", "scatter"]
    items: Binding
    x: Binding
    x_label: _text(120) | None = None  # type: ignore[valid-type]
    y: Annotated[list[Labelled], Len(1, MAX_SERIES)]
    stacked: Annotated[bool, Strict()] = False
    unit: Unit | None = None  # type: ignore[valid-type]
    format: Literal["number", "percent", "currency"] = "number"

    @model_validator(mode="after")
    def _series(self) -> ChartWidget:
        if self.type == "pie" and len(self.y) != 1:
            raise _rule(RULE_PIE_ONE, "y")
        if self.type == "scatter" and len(self.y) != 1:
            raise _rule(RULE_SCATTER_ONE, "y")
        if self.stacked and self.type not in ("bar", "area"):
            raise _rule(RULE_STACKED, "stacked")
        return self


class ListFields(_Strict):
    title: Binding
    subtitle: Binding | None = None
    tag: Binding | None = None
    detail: Binding | None = None


class ListWidget(_Common):
    type: Literal["list"]
    items: Binding
    fields: ListFields
    tag_colors: TagColors | None = None


class AgendaFields(_Strict):
    start: Binding
    end: Binding | None = None
    title: Binding
    tag: Binding | None = None
    detail: Binding | None = None


class AgendaWidget(_Common):
    type: Literal["agenda"]
    items: Binding
    fields: AgendaFields
    tag_colors: TagColors | None = None
    expand: Annotated[list[Labelled], Len(0, MAX_EXPAND)] | None = None


class TextWidget(_Common):
    type: Literal["text"]
    value: Binding | None = None
    text: _text(MAX_TEXT_CHARS, lines=True, required=True) | None = None  # type: ignore[valid-type]

    @model_validator(mode="after")
    def _one(self) -> TextWidget:
        if (self.value is None) == (self.text is None):
            raise _rule(RULE_VALUE_OR_TEXT)
        return self


Widget = Annotated[
    Union[KpiWidget, TableWidget, ChartWidget, ListWidget, AgendaWidget, TextWidget],
    Field(discriminator="type"),
]


class Layout(_Strict):
    version: Literal[2]
    title: ShellTitle  # type: ignore[valid-type]
    description: ShellDescription | None = None  # type: ignore[valid-type]
    widgets: Annotated[list[Widget], Len(1, MAX_WIDGETS)]

    @model_validator(mode="after")
    def _ids(self) -> Layout:
        seen: set[str] = set()
        for index, widget in enumerate(self.widgets):
            if widget.id in seen:
                raise _rule(RULE_ID_TWICE, f"widgets[{index}].id")
            seen.add(widget.id)
        return self


class _Shell(_Strict):  # a stored layout: its widgets are read one by one
    version: Literal[2]
    title: ShellTitle  # type: ignore[valid-type]
    description: ShellDescription | None = None  # type: ignore[valid-type]
    widgets: Annotated[list[Any], Len(1, MAX_WIDGETS)]


_WIDGET = TypeAdapter(Widget)
_TITLE = TypeAdapter(Title)


# ---------------------------------------------------------------------------
# Refusal texts
# ---------------------------------------------------------------------------
def _field_names() -> frozenset[str]:
    names: set[str] = set()
    for model in (Labelled, Column, KpiWidget, TableWidget, ChartWidget, ListFields,
                  ListWidget, AgendaFields, AgendaWidget, TextWidget, Layout):
        names.update(model.model_fields)
    return frozenset(names)


_FIELDS = _field_names()


def _where(loc: tuple[Any, ...], field: str | None) -> str:
    """``('widgets', 2, 'table', 'columns', 1, 'path')`` ->
    ``widgets[2].columns[1].path``. The union tag after a widget's index is
    left out; a part that is no field name (a tag of ``tag_colors``, a dict
    key marker) ends the place, so nothing that was sent is repeated."""
    out = ""
    for index, part in enumerate(loc):
        if isinstance(part, int):
            out += f"[{part}]"
            continue
        if index == 2 and loc[0] == "widgets" and part in WIDGET_TYPES:
            continue
        if part not in _FIELDS:
            break
        out += f".{part}" if out else part
        if part == "tag_colors":
            break
    if field:
        out += f".{field}" if out and not field.startswith("[") else field
    return out or "layout"


def _rule_text(error: dict[str, Any]) -> str:
    if error["type"] == "union_tag_invalid":
        return "must be one of " + ", ".join(WIDGET_TYPES)
    if error["type"] == "union_tag_not_found":
        return "is required"
    return v1._rule_text(error)


def refusal(exc: ValidationError) -> LayoutError:
    """The first error of ``exc`` as one fixed text with its place."""
    errors = exc.errors(include_input=False, include_url=False)
    if not errors:
        return LayoutError("layout: invalid value")
    first = errors[0]
    field = (first.get("ctx") or {}).get("field")
    loc = tuple(first["loc"])
    if first["type"] == "extra_forbidden":
        loc = loc[:-1]  # the unknown key itself is never named
    if first["type"] in ("union_tag_invalid", "union_tag_not_found"):
        field = "type"
    return LayoutError(f"{_where(loc, field)}: {_rule_text(first)}")


# ---------------------------------------------------------------------------
# Bindings against the contract
# ---------------------------------------------------------------------------
_SCALARS = frozenset({"string", "number", "integer", "boolean", "null"})
_NUMBERS = frozenset({"number", "integer"})


def _is_value(node: Any) -> bool:
    kinds = types_of(node)
    return bool(kinds) and kinds <= _SCALARS


def _is_number(node: Any) -> bool:
    kinds = types_of(node)
    return bool(kinds & _NUMBERS) and kinds <= _NUMBERS | {"null"}


def _is_text(node: Any) -> bool:
    kinds = types_of(node)
    return "string" in kinds and kinds <= {"string", "null"}


def _list_of(node: Any, item: Callable[[Any], bool]) -> bool:
    return types_of(node) == {"array"} and item(node.get("items"))


def _is_objects(node: Any) -> bool:
    return _list_of(node, lambda n: types_of(n) == {"object"})


_Kind = tuple[Callable[[Any], bool], str]
VALUE: _Kind = (_is_value, NEEDS_VALUE)
NUMBER: _Kind = (_is_number, NEEDS_NUMBER)
TEXT: _Kind = (_is_text, NEEDS_TEXT)
TEXTS: _Kind = (lambda n: _is_text(n) or _list_of(n, _is_text), NEEDS_TEXT)
NUMBERS: _Kind = (lambda n: _list_of(n, _is_number), NEEDS_NUMBERS)
OBJECTS: _Kind = (_is_objects, NEEDS_OBJECTS)


def _need(schema: Any, place: str, path: str, kind: _Kind) -> dict[str, Any]:
    node = walk(schema, parse_binding(path))
    if node is None:
        raise LayoutError(f"{place}: {NOT_IN_CONTRACT}")
    check, rule = kind
    if not check(node):
        raise LayoutError(f"{place}: {rule}")
    return node


def _check_widget(index: int, widget: Any, contract: dict[str, Any]) -> None:
    at = f"widgets[{index}]"
    if isinstance(widget, KpiWidget):
        _need(contract, f"{at}.value", widget.value, VALUE)
        if widget.delta is not None:
            _need(contract, f"{at}.delta", widget.delta, VALUE)
        if widget.trend is not None:
            _need(contract, f"{at}.trend", widget.trend, NUMBERS)
        return
    if isinstance(widget, TextWidget):
        if widget.value is not None:
            _need(contract, f"{at}.value", widget.value, TEXTS)
        return
    item = _need(contract, f"{at}.items", widget.items, OBJECTS)["items"]
    if isinstance(widget, TableWidget):
        for k, column in enumerate(widget.columns):
            _need(item, f"{at}.columns[{k}].path", column.path, VALUE)
    elif isinstance(widget, ChartWidget):
        _need(item, f"{at}.x", widget.x, NUMBER if widget.type == "scatter" else VALUE)
        for k, series in enumerate(widget.y):
            _need(item, f"{at}.y[{k}].path", series.path, NUMBER)
    elif isinstance(widget, ListWidget):
        for name in ("title", "subtitle", "tag", "detail"):
            path = getattr(widget.fields, name)
            if path is not None:
                _need(item, f"{at}.fields.{name}", path, VALUE)
    elif isinstance(widget, AgendaWidget):
        for name in ("start", "end", "title", "tag", "detail"):
            path = getattr(widget.fields, name)
            if path is not None:
                kind = TEXT if name in ("start", "end") else VALUE
                _need(item, f"{at}.fields.{name}", path, kind)
        for k, extra in enumerate(widget.expand or []):
            _need(item, f"{at}.expand[{k}].path", extra.path, VALUE)


def validate_layout(raw: Any, contract: dict[str, Any]) -> Layout:
    """``raw`` as a checked layout whose every binding fits ``contract`` (a
    contract ``check_contract`` accepted); :class:`LayoutError` otherwise."""
    if not isinstance(raw, dict):
        raise LayoutError("layout: must be an object")
    try:
        layout = Layout.model_validate(raw)
    except ValidationError as exc:
        raise refusal(exc) from None
    for index, widget in enumerate(layout.widgets):
        _check_widget(index, widget, contract)
    return layout


def layout_dict(layout: Layout) -> dict[str, Any]:
    """The layout as stored and served: defaults written out, absent options
    left out."""
    return layout.model_dump(mode="json", exclude_none=True)


def layout_json(layout: Layout) -> str:
    return json.dumps(layout_dict(layout), ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)


# ---------------------------------------------------------------------------
# Stored rows
# ---------------------------------------------------------------------------
def _load(raw: Any) -> dict[str, Any]:
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    if isinstance(raw, str):
        raw = json.loads(raw, parse_constant=_no_constant)
    if not isinstance(raw, dict):
        raise LayoutError("layout: must be an object")
    return raw


def _unsupported(index: int, raw: Any, taken: set[str]) -> dict[str, Any]:
    own = raw.get("id") if isinstance(raw, dict) else None
    wid = own if isinstance(own, str) and ID_RE.fullmatch(own) else f"w{index}"
    if wid in taken:
        wid = f"w{index}"
    while wid in taken:  # at most 12 widgets: a few "_" at most
        wid += "_"
    title = raw.get("title") if isinstance(raw, dict) else None
    try:
        title = _TITLE.validate_python(title)
    except ValidationError:
        title = f"Widget {index + 1}"
    return {"id": wid, "type": UNSUPPORTED, "title": title}


def read_layout(raw: Any) -> dict[str, Any]:
    """A stored layout (JSON text or a dict) for the page: the shell checked
    strictly (``ValueError`` when broken), each widget alone; a widget that
    fails, or repeats an earlier widget's id, is ``unsupported``."""
    data = _load(raw)
    try:
        shell = _Shell.model_validate(data)
    except ValidationError as exc:
        raise refusal(exc) from None
    checked: list[dict[str, Any] | None] = []
    taken: set[str] = set()
    for item in shell.widgets:
        try:
            widget = _WIDGET.validate_python(item)
        except ValidationError:
            checked.append(None)
            continue
        if widget.id in taken:
            checked.append(None)
            continue
        taken.add(widget.id)
        checked.append(widget.model_dump(mode="json", exclude_none=True))
    widgets: list[dict[str, Any]] = []
    for index, (item, widget) in enumerate(zip(shell.widgets, checked)):
        if widget is None:
            widget = _unsupported(index, item, taken)
            taken.add(widget["id"])
        widgets.append(widget)
    out: dict[str, Any] = {"version": VERSION, "title": shell.title}
    if shell.description is not None:
        out["description"] = shell.description
    out["widgets"] = widgets
    return out


# ---------------------------------------------------------------------------
# A chat dashboard (v1) as a saved one
# ---------------------------------------------------------------------------
ANY_CELL = {"type": ["number", "string", "null"], "maxLength": v1.MAX_CELL_CHARS}
NUMBER_CELL = {"type": ["number", "null"]}
KPI_VALUE = {"type": ["number", "string"], "maxLength": v1.MAX_KPI_VALUE_CHARS}


def _label(name: str, index: int) -> str:
    label = name[:120].rstrip()
    return label if label.strip() else f"Column {index + 1}"


def _block(wid: str, block: dict[str, Any], data: dict[str, Any],
           props: dict[str, Any]) -> list[bool]:
    """Puts one v1 data block in ``data`` and ``props``; answers which
    columns hold only numbers (or null)."""
    columns, rows = block["columns"], block["rows"]
    numeric = [all(row[k] is None or v1._is_number(row[k]) for row in rows)
               for k in range(len(columns))]
    data[wid] = [{f"c{k}": cell for k, cell in enumerate(row)} for row in rows]
    props[wid] = {
        "type": "array", "maxItems": v1.MAX_ROWS,
        "items": {
            "type": "object", "additionalProperties": False,
            "required": [f"c{k}" for k in range(len(columns))],
            "properties": {f"c{k}": dict(NUMBER_CELL if numeric[k] else ANY_CELL)
                           for k in range(len(columns))},
        },
    }
    return numeric


def _kpi(wid: str, w: dict[str, Any], data: dict[str, Any],
         props: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {"value": w["value"]}
    schema: dict[str, Any] = {"value": dict(KPI_VALUE)}
    out: dict[str, Any] = {"value": f"{wid}.value"}
    if "delta" in w:
        values["delta"] = w["delta"]
        schema["delta"] = {"type": "number"}
        out["delta"] = f"{wid}.delta"
    if "trend" in w:
        values["trend"] = list(w["trend"])
        schema["trend"] = {"type": "array", "maxItems": v1.MAX_TREND_POINTS,
                           "items": {"type": "number"}}
        out["trend"] = f"{wid}.trend"
    data[wid] = values
    props[wid] = {"type": "object", "additionalProperties": False,
                  "required": list(values), "properties": schema}
    for key in ("unit", "delta_label", "better"):
        if key in w:
            out[key] = w[key]
    return out


def convert_v1(spec: Any) -> tuple[Layout, dict[str, Any], dict[str, Any]]:
    """A chat dashboard's spec as ``(layout, contract, data)``. The spec is
    checked again (``DashboardError``); the contract's caps can refuse one
    with too many columns in all (``SchemaError``, ``contract: ...``)."""
    spec = v1.as_json(v1.validate_spec(spec))
    data: dict[str, Any] = {}
    props: dict[str, Any] = {}
    widgets: list[dict[str, Any]] = []
    for index, w in enumerate(spec["widgets"]):
        wid = f"w{index}"
        out: dict[str, Any] = {"id": wid, "type": w["type"], "title": w["title"],
                               "size": w.get("size", 1)}
        if w["type"] == "kpi":
            out.update(_kpi(wid, w, data, props))
        else:
            columns = w["data"]["columns"]
            numeric = _block(wid, w["data"], data, props)
            out["items"] = wid
            if w["type"] == "table":
                out["columns"] = [
                    {"label": _label(name, k), "path": f"c{k}",
                     "format": "number" if numeric[k] else "text"}
                    for k, name in enumerate(columns)]
            else:
                x = columns.index(w["x"])
                out.update(x=f"c{x}", x_label=_label(w["x"], x),
                           y=[{"label": _label(name, columns.index(name)),
                               "path": f"c{columns.index(name)}"} for name in w["y"]],
                           stacked=w.get("stacked", False),
                           format=w.get("format", "number"))
                for key in ("unit", "note"):
                    if key in w:
                        out[key] = w[key]
        widgets.append(out)
    contract = check_contract({"type": "object", "additionalProperties": False,
                               "required": list(props), "properties": props})
    raw: dict[str, Any] = {"version": VERSION,
                           "title": cut_utf16(spec["title"], MAX_TITLE_UNITS).rstrip()
                           or "Dashboard", "widgets": widgets}
    description = cut_utf16(" ".join(spec.get("description", "").split()),
                            MAX_DESCRIPTION_UNITS).rstrip()
    if description:
        raw["description"] = description
    layout = validate_layout(raw, contract)
    if validate(contract, data):
        raise LayoutError("dashboard: the data does not match its contract")
    return layout, contract, data
