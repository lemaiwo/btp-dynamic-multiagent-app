"""Layout version 2 of a saved dashboard (``agents/webchat/dashboard_layout.py``):
the shape, every binding against the data contract, the refusal texts (a
place and a fixed rule, never a value), and the reading of stored rows.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_dashboard_layout.py -q
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.json_schema_subset import check_contract  # noqa: E402
from agents.webchat import dashboard_layout as dl  # noqa: E402

CONTRACT = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "total": {"type": ["number", "null"]},
        "label": {"type": "string", "maxLength": 40},
        "change": {"type": "number"},
        "history": {"type": "array", "maxItems": 60, "items": {"type": "number"}},
        "summary": {"type": "string", "maxLength": 2000},
        "notes": {"type": "array", "maxItems": 10,
                  "items": {"type": "string", "maxLength": 200}},
        "meta": {"type": "object", "properties": {
            "owner": {"type": "string", "maxLength": 40}}},
        "anything": {"maxItems": 10, "maxLength": 10},  # untyped, both caps
        "maybe_rows": {"type": ["array", "null"], "maxItems": 5,
                       "items": {"type": "object", "properties": {}}},
        "matrix": {"type": "array", "maxItems": 5,
                   "items": {"type": "array", "maxItems": 5, "items": {"type": "number"}}},
        "rows": {"type": "array", "maxItems": 100, "items": {
            "type": "object", "properties": {
                "name": {"type": "string", "maxLength": 80},
                "amount": {"type": ["number", "null"]},
                "count": {"type": "integer"},
                "start": {"type": "string", "maxLength": 40},
                "end": {"type": ["string", "null"], "maxLength": 40},
                "status": {"enum": ["open", "closed"]},
                "tags": {"type": "array", "maxItems": 5,
                         "items": {"type": "string", "maxLength": 20}},
                "info": {"type": "object", "properties": {"x": {"type": "number"}}},
            }}},
    },
}


def full_layout() -> dict:
    """One widget of every type, every binding valid."""
    return {
        "version": 2, "title": "Team overview", "description": "All in one place",
        "widgets": [
            {"id": "kpi_total", "type": "kpi", "title": "Total", "value": "total",
             "delta": "change", "trend": "history", "unit": "EUR", "delta_label": "vs last",
             "better": "higher", "format": "currency"},
            {"id": "table1", "type": "table", "title": "Rows", "items": "rows",
             "columns": [{"label": "Name", "path": "name"},
                         {"label": "Amount", "path": "amount", "format": "number"},
                         {"label": "X", "path": "info.x"},
                         {"label": "First tag", "path": "tags[0]"}]},
            {"id": "bar1", "type": "bar", "title": "Amounts", "items": "rows", "x": "name",
             "x_label": "Name", "y": [{"label": "Amount", "path": "amount"},
                                      {"label": "Count", "path": "count"}],
             "stacked": True, "size": 2, "note": "line one\nline two"},
            {"id": "line1", "type": "line", "title": "L", "items": "rows", "x": "start",
             "y": [{"label": "A", "path": "amount"}], "format": "percent"},
            {"id": "area1", "type": "area", "title": "A", "items": "rows", "x": "name",
             "y": [{"label": "A", "path": "amount"}]},
            {"id": "pie1", "type": "pie", "title": "P", "items": "rows", "x": "name",
             "y": [{"label": "A", "path": "count"}]},
            {"id": "scatter1", "type": "scatter", "title": "S", "items": "rows", "x": "amount",
             "y": [{"label": "C", "path": "count"}]},
            {"id": "list1", "type": "list", "title": "Items", "items": "rows",
             "fields": {"title": "name", "subtitle": "status", "tag": "status",
                        "detail": "amount"},
             "tag_colors": {"open": "green", "closed": "grey"}},
            {"id": "agenda1", "type": "agenda", "title": "Agenda", "items": "rows",
             "fields": {"start": "start", "end": "end", "title": "name", "tag": "status"},
             "expand": [{"label": "Owner", "path": "name"}], "hidden": True},
            {"id": "text1", "type": "text", "title": "Summary", "value": "summary"},
            {"id": "text2", "type": "text", "title": "Static", "text": "Fixed\ntext"},
            {"id": "text3", "type": "text", "title": "Notes", "value": "notes"},
        ],
    }


def refusal(layout: dict, contract: dict = CONTRACT) -> str:
    with pytest.raises(dl.LayoutError) as info:
        dl.validate_layout(layout, contract)
    return str(info.value)


def with_widget(index: int, **changes) -> dict:
    layout = full_layout()
    widget = layout["widgets"][index]
    widget.update(changes)
    return layout


def test_the_contract_of_these_tests_is_a_valid_contract() -> None:
    check_contract(CONTRACT)


def test_every_widget_type_is_valid() -> None:
    layout = dl.validate_layout(full_layout(), CONTRACT)
    types = [w.type for w in layout.widgets]
    assert set(types) == set(dl.WIDGET_TYPES)
    assert len(layout.widgets) == 12


def test_defaults_are_written_out_and_absent_options_left_out() -> None:
    raw = {"version": 2, "title": "T", "widgets": [
        {"id": "a", "type": "table", "title": "T", "items": "rows",
         "columns": [{"label": "N", "path": "name"}]}]}
    out = json.loads(dl.layout_json(dl.validate_layout(raw, CONTRACT)))
    widget = out["widgets"][0]
    assert widget["size"] == 1 and widget["hidden"] is False
    assert widget["columns"][0]["format"] == "text"
    assert "note" not in widget and "description" not in out
    assert dl.layout_json(dl.validate_layout(raw, CONTRACT)) == json.dumps(
        out, ensure_ascii=False, separators=(",", ":"))


# --- binding rules ---------------------------------------------------------------

@pytest.mark.parametrize("index, changes, expected", [
    (0, {"value": "nope"}, "widgets[0].value: not in the data contract"),
    (0, {"value": "meta"}, "widgets[0].value: must be a value in the data contract"),
    (0, {"value": "anything"}, "widgets[0].value: must be a value in the data contract"),
    (0, {"delta": "history"}, "widgets[0].delta: must be a value in the data contract"),
    (0, {"trend": "total"}, "widgets[0].trend: must be a list of numbers in the data contract"),
    (0, {"trend": "notes"}, "widgets[0].trend: must be a list of numbers in the data contract"),
    (0, {"trend": "gone"}, "widgets[0].trend: not in the data contract"),
    (1, {"items": "total"}, "widgets[1].items: must be a list of objects in the data contract"),
    (1, {"items": "matrix"}, "widgets[1].items: must be a list of objects in the data contract"),
    (1, {"items": "maybe_rows"},
     "widgets[1].items: must be a list of objects in the data contract"),
    (1, {"items": "nowhere"}, "widgets[1].items: not in the data contract"),
    (1, {"columns": [{"label": "N", "path": "name"}, {"label": "Z", "path": "zzz"}]},
     "widgets[1].columns[1].path: not in the data contract"),
    (1, {"columns": [{"label": "N", "path": "info"}]},
     "widgets[1].columns[0].path: must be a value in the data contract"),
    (1, {"columns": [{"label": "N", "path": "total"}]},
     "widgets[1].columns[0].path: not in the data contract"),
    (2, {"y": [{"label": "A", "path": "amount"}, {"label": "N", "path": "name"}]},
     "widgets[2].y[1].path: must be a number in the data contract"),
    (2, {"y": [{"label": "S", "path": "status"}]},
     "widgets[2].y[0].path: must be a number in the data contract"),
    (2, {"x": "tags"}, "widgets[2].x: must be a value in the data contract"),
    (2, {"x": "missing"}, "widgets[2].x: not in the data contract"),
    (6, {"x": "name"}, "widgets[6].x: must be a number in the data contract"),
    (7, {"fields": {"title": "info"}},
     "widgets[7].fields.title: must be a value in the data contract"),
    (7, {"fields": {"title": "name", "detail": "nowhere"}},
     "widgets[7].fields.detail: not in the data contract"),
    (8, {"fields": {"start": "count", "title": "name"}},
     "widgets[8].fields.start: must be a text in the data contract"),
    (8, {"fields": {"start": "start", "end": "amount", "title": "name"}},
     "widgets[8].fields.end: must be a text in the data contract"),
    (8, {"expand": [{"label": "A", "path": "tags"}]},
     "widgets[8].expand[0].path: must be a value in the data contract"),
    (9, {"value": "total"}, "widgets[9].value: must be a text in the data contract"),
    (9, {"value": "history"}, "widgets[9].value: must be a text in the data contract"),
])
def test_each_binding_rule_is_refused_with_its_text(index, changes, expected) -> None:
    assert refusal(with_widget(index, **changes)) == expected


def test_the_first_failing_binding_wins_in_widget_order() -> None:
    layout = full_layout()
    layout["widgets"][3]["x"] = "gone"
    layout["widgets"][1]["items"] = "gone"
    assert refusal(layout) == "widgets[1].items: not in the data contract"


def test_a_nullable_number_is_a_number_and_integer_counts() -> None:
    layout = with_widget(2, y=[{"label": "A", "path": "amount"}, {"label": "C", "path": "count"}])
    dl.validate_layout(layout, CONTRACT)


# --- shape rules -----------------------------------------------------------------

@pytest.mark.parametrize("mutate, expected", [
    (lambda w: w[1].update(id="kpi_total"), "widgets[1].id: names a widget id twice"),
    (lambda w: w[5].update(y=[{"label": "A", "path": "count"}, {"label": "B", "path": "amount"}]),
     "widgets[5].y: a pie chart has exactly one series"),
    (lambda w: w[6].update(y=[{"label": "A", "path": "count"}, {"label": "B", "path": "amount"}]),
     "widgets[6].y: a scatter chart has exactly one series"),
    (lambda w: w[3].update(stacked=True),
     "widgets[3].stacked: only bar and area charts can be stacked"),
    (lambda w: w[9].update(text="also"), "widgets[9]: give value or text, not both"),
    (lambda w: w[9].pop("value"), "widgets[9]: give value or text, not both"),
    (lambda w: w[0].update(extra=1), "widgets[0]: unknown key"),
    (lambda w: w[0].pop("title"), "widgets[0].title: is required"),
    (lambda w: w[0].update(type="gauge"),
     "widgets[0].type: must be one of kpi, table, bar, line, area, pie, scatter, list, "
     "agenda, text"),
    (lambda w: w[0].pop("type"), "widgets[0].type: is required"),
    (lambda w: w[0].update(format="money"),
     "widgets[0].format: must be one of number, percent, currency, hours, date, datetime, "
     "time or text"),
    (lambda w: w[2].update(format="hours"),
     "widgets[2].format: must be one of number, percent or currency"),
    (lambda w: w[0].update(id="Bad-Id"), "widgets[0].id: not a widget id"),
    (lambda w: w[0].update(id="a" * 33), "widgets[0].id: not a widget id"),
    (lambda w: w[0].update(size=3), "widgets[0].size: must be 1 or 2"),
    (lambda w: w[0].update(size=True), "widgets[0].size: must be a number"),
    (lambda w: w[0].update(hidden="yes"), "widgets[0].hidden: must be true or false"),
    (lambda w: w[0].update(title="x" * 121), "widgets[0].title: at most 120 characters"),
    (lambda w: w[0].update(title="  "), "widgets[0].title: must not be empty"),
    (lambda w: w[0].update(title="a\nb"), "widgets[0].title: contains a control character"),
    (lambda w: w[0].update(title="a\u202eb"), "widgets[0].title: contains a control character"),
    (lambda w: w[0].update(title="a\u2028b"), "widgets[0].title: contains a control character"),
    (lambda w: w[0].update(unit="x" * 13), "widgets[0].unit: at most 12 characters"),
    (lambda w: w[0].update(delta_label="x" * 61), "widgets[0].delta_label: at most 60 characters"),
    (lambda w: w[0].update(better="up"), "widgets[0].better: must be one of higher or lower"),
    (lambda w: w[0].update(note="x" * 301), "widgets[0].note: at most 300 characters"),
    (lambda w: w[0].update(value="1abc"), "widgets[0].value: not a valid path"),
    (lambda w: w[0].update(value="rows[-1]"), "widgets[0].value: not a valid path"),
    (lambda w: w[0].update(value=5), "widgets[0].value: must be a text"),
    (lambda w: w[1].update(columns=[]), "widgets[1].columns: at least 1 item"),
    (lambda w: w[1].update(columns=[{"label": "N", "path": "name"}] * 21),
     "widgets[1].columns: at most 20 items"),
    (lambda w: w[1].update(columns=[{"label": "", "path": "name"}]),
     "widgets[1].columns[0].label: must not be empty"),
    (lambda w: w[2].update(y=[{"label": "A", "path": "amount"}] * 9),
     "widgets[2].y: at most 8 items"),
    (lambda w: w[2].update(x_label="x" * 121), "widgets[2].x_label: at most 120 characters"),
    (lambda w: w[7].update(fields={"subtitle": "name"}), "widgets[7].fields.title: is required"),
    (lambda w: w[7].update(tag_colors={"open": "purple"}),
     "widgets[7].tag_colors: must be one of green, red, orange, blue, yellow or grey"),
    (lambda w: w[7].update(tag_colors={"x" * 41: "green"}),
     "widgets[7].tag_colors: at most 40 characters"),
    (lambda w: w[7].update(tag_colors={"": "green"}), "widgets[7].tag_colors: must not be empty"),
    (lambda w: w[7].update(tag_colors={f"t{i}": "green" for i in range(21)}),
     "widgets[7].tag_colors: at most 20 items"),
    (lambda w: w[8].update(expand=[{"label": "A", "path": "name"}] * 11),
     "widgets[8].expand: at most 10 items"),
    (lambda w: w[10].update(text="x" * 2001), "widgets[10].text: at most 2000 characters"),
    (lambda w: w[0].update(trend=None, delta=None), None),
])
def test_shape_rules(mutate, expected) -> None:
    layout = full_layout()
    mutate(layout["widgets"])
    if expected is None:
        dl.validate_layout(layout, CONTRACT)
    else:
        assert refusal(layout) == expected


@pytest.mark.parametrize("mutate, expected", [
    (lambda lay: lay.update(version=1), "version: must be one of 2"),
    (lambda lay: lay.update(version=True), "version: must be one of 2"),
    (lambda lay: lay.pop("version"), "version: is required"),
    (lambda lay: lay.update(title="x" * 121), "title: at most 120 characters"),
    (lambda lay: lay.update(title="\U0001F600" * 61), "title: at most 120 characters"),
    (lambda lay: lay.update(description="a\nb"), "description: contains a control character"),
    (lambda lay: lay.update(description="x" * 301), "description: at most 300 characters"),
    (lambda lay: lay.update(widgets=[]), "widgets: at least 1 item"),
    (lambda lay: lay.update(widgets=lay["widgets"] + [lay["widgets"][9]]),
     "widgets: at most 12 items"),
    (lambda lay: lay.update(more=1), "layout: unknown key"),
    (lambda lay: lay["widgets"].__setitem__(0, "kpi"), "widgets[0]: must be an object"),
])
def test_shell_rules(mutate, expected) -> None:
    layout = full_layout()
    mutate(layout)
    assert refusal(layout) == expected


def test_a_layout_that_is_no_object_is_refused() -> None:
    for raw in (None, [], "layout", 3):
        assert refusal(raw) == "layout: must be an object"


def test_a_title_of_120_utf16_units_is_accepted() -> None:
    layout = full_layout()
    layout["title"] = "\U0001F600" * 60
    dl.validate_layout(layout, CONTRACT)


# --- refusals never quote what was sent --------------------------------------------

LONG_KEY = "k" * 300
MARKUP = "<script>alert(1)</script>"


@pytest.mark.parametrize("mutate", [
    lambda w: w[0].update({LONG_KEY: 1}),
    lambda w: w[0].update({"title_secret_name": 1}),
    lambda w: w[0].update(value=MARKUP),
    lambda w: w[0].update(value="secret_path_name"),
    lambda w: w[1].update(columns=[{"label": "N", "path": "secret_column_x"}]),
    lambda w: w[0].update(type=MARKUP),
    lambda w: w[0].update(format=MARKUP),
    lambda w: w[7].update(tag_colors={MARKUP: "purple"}),
    lambda w: w[7].update(tag_colors={"title": MARKUP}),
    lambda w: w[7].update(tag_colors={LONG_KEY: "green"}),
    lambda w: w[0].update(title=MARKUP + "\n"),
    lambda w: w[0].update(id=MARKUP),
    lambda w: w[0].update(unit=MARKUP),
])
def test_refusals_quote_nothing(mutate) -> None:
    layout = full_layout()
    mutate(layout["widgets"])
    text = refusal(layout)
    for needle in (LONG_KEY[:20], "script", "secret", "alert", "title_secret"):
        assert needle not in text
    assert text.startswith("widgets[")


def test_an_unknown_key_at_the_root_is_not_named() -> None:
    layout = full_layout()
    layout[LONG_KEY] = 1
    assert refusal(layout) == "layout: unknown key"


# --- reading stored rows -----------------------------------------------------------

def stored(layout: dict) -> str:
    return json.dumps(layout)


def test_read_layout_keeps_valid_widgets_with_defaults() -> None:
    out = dl.read_layout(stored(full_layout()))
    assert out["version"] == 2 and out["title"] == "Team overview"
    assert [w["id"] for w in out["widgets"]] == [w["id"] for w in full_layout()["widgets"]]
    assert out["widgets"][1]["size"] == 1
    assert dl.read_layout(full_layout()) == out  # a dict reads the same


def test_read_layout_turns_unknown_and_broken_widgets_into_unsupported() -> None:
    layout = full_layout()
    layout["widgets"][0] = {"id": "gauge1", "type": "gauge", "title": "Speed", "value": "x"}
    layout["widgets"][1] = {"id": "Bad Id", "type": "table", "title": "x" * 200}
    layout["widgets"][2]["unknown"] = True
    layout["widgets"][3] = "not an object"
    layout["widgets"][4]["id"] = layout["widgets"][5]["id"]  # a duplicate
    out = dl.read_layout(stored(layout))["widgets"]
    assert out[0] == {"id": "gauge1", "type": "unsupported", "title": "Speed"}
    assert out[1] == {"id": "w1", "type": "unsupported", "title": "Widget 2"}
    assert out[2] == {"id": "bar1", "type": "unsupported", "title": "Amounts"}
    assert out[3] == {"id": "w3", "type": "unsupported", "title": "Widget 4"}
    assert out[4]["type"] == "area" and out[4]["id"] == "pie1"
    assert out[5]["type"] == "unsupported" and out[5]["title"] == "P"
    ids = [w["id"] for w in out]
    assert len(ids) == len(set(ids))


def test_read_layout_never_takes_a_bad_title_into_unsupported() -> None:
    layout = full_layout()
    layout["widgets"][0] = {"id": "a1", "type": "gauge", "title": "a\nb"}
    out = dl.read_layout(stored(layout))["widgets"][0]
    assert out == {"id": "a1", "type": "unsupported", "title": "Widget 1"}


def test_unsupported_ids_never_collide_with_real_ones() -> None:
    layout = full_layout()
    layout["widgets"][0]["id"] = "w1"
    layout["widgets"][1] = {"type": "gauge"}
    out = dl.read_layout(stored(layout))["widgets"]
    assert out[0]["id"] == "w1" and out[1]["id"] != "w1"


@pytest.mark.parametrize("mutate", [
    lambda lay: lay.update(version=1),
    lambda lay: lay.update(title=""),
    lambda lay: lay.update(widgets=[]),
    lambda lay: lay.update(widgets="x"),
    lambda lay: lay.update(extra=1),
    lambda lay: lay.update(widgets=lay["widgets"] + lay["widgets"][:1]),
])
def test_read_layout_refuses_a_broken_shell(mutate) -> None:
    layout = full_layout()
    mutate(layout)
    with pytest.raises(ValueError):
        dl.read_layout(stored(layout))


@pytest.mark.parametrize("raw", ["not json", "[]", '{"version": NaN}', b"\xff", None])
def test_read_layout_refuses_what_is_not_a_layout(raw) -> None:
    with pytest.raises(ValueError):
        dl.read_layout(raw)


def test_the_module_stays_small() -> None:
    lines = Path(dl.__file__).read_text(encoding="utf-8").count("\n")
    assert lines < 600


def test_validate_does_not_change_the_input() -> None:
    raw = full_layout()
    before = copy.deepcopy(raw)
    dl.validate_layout(raw, CONTRACT)
    assert raw == before
