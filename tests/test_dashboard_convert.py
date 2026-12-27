"""The conversion of a chat dashboard (the v1 spec ``create_dashboard`` stores)
into a saved dashboard: layout version 2, a data contract and the first data
(``agents/webchat/dashboard_layout.convert_v1``).

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_dashboard_convert.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.json_paths import resolve  # noqa: E402
from agents.json_schema_subset import check_contract, validate  # noqa: E402
from agents.webchat import dashboard as v1  # noqa: E402
from agents.webchat import dashboard_layout as dl  # noqa: E402

SALES = {"columns": ["Month", "Revenue.total[EUR]", "Orders"],
         "rows": [["Jan", 10.5, 3], ["Feb", None, 4], ["Mar", 12, None]]}
POINTS = {"columns": ["x", "y"], "rows": [[1, 2.5], [2, 3], [3, None]]}


def spec() -> dict:
    raw = {
        "title": "Quarter review",
        "description": "Sales and orders\nper month",
        "widgets": [
            {"type": "bar", "title": "Revenue", "data": SALES, "x": "Month",
             "y": ["Revenue.total[EUR]", "Orders"], "stacked": True, "unit": "EUR",
             "format": "currency", "size": 2, "note": "first\nsecond"},
            {"type": "line", "title": "Trend", "data": SALES, "x": "Month", "y": ["Orders"]},
            {"type": "area", "title": "Area", "data": SALES, "x": "Month",
             "y": ["Revenue.total[EUR]"]},
            {"type": "pie", "title": "Share", "data": SALES, "x": "Month", "y": ["Orders"]},
            {"type": "scatter", "title": "Points", "data": POINTS, "x": "x", "y": ["y"]},
            {"type": "kpi", "title": "Total", "value": 42.5, "unit": "EUR", "delta": -1.5,
             "delta_label": "vs Q1", "better": "higher", "trend": [1, 2, 3], "size": 2},
            {"type": "kpi", "title": "Status", "value": "On track"},
            {"type": "table", "title": "Detail", "data": SALES},
        ],
    }
    return v1.parse_dashboard(v1.build_dashboard(v1.validate_spec(raw)))


def test_every_v1_widget_type_converts_and_validates_three_ways() -> None:
    layout, contract, data = dl.convert_v1(spec())
    assert {w.type for w in layout.widgets} >= set(v1.WIDGET_TYPES)
    check_contract(contract)
    assert validate(contract, data) == []
    again = dl.validate_layout(json.loads(dl.layout_json(layout)), contract)
    assert dl.layout_json(again) == dl.layout_json(layout)


def test_ids_titles_and_options() -> None:
    layout, _, _ = dl.convert_v1(spec())
    assert [w.id for w in layout.widgets] == [f"w{i}" for i in range(8)]
    assert layout.title == "Quarter review"
    assert layout.description == "Sales and orders per month"
    bar = layout.widgets[0]
    assert (bar.type, bar.title, bar.items, bar.x, bar.x_label) == (
        "bar", "Revenue", "w0", "c0", "Month")
    assert [(y.label, y.path) for y in bar.y] == [("Revenue.total[EUR]", "c1"), ("Orders", "c2")]
    assert (bar.stacked, bar.unit, bar.format, bar.size, bar.note) == (
        True, "EUR", "currency", 2, "first\nsecond")
    kpi = layout.widgets[5]
    assert (kpi.value, kpi.delta, kpi.trend) == ("w5.value", "w5.delta", "w5.trend")
    assert (kpi.unit, kpi.delta_label, kpi.better, kpi.size) == ("EUR", "vs Q1", "higher", 2)
    text_kpi = layout.widgets[6]
    assert text_kpi.delta is None and text_kpi.trend is None


def test_tables_get_cell_keys_and_numeric_columns_number() -> None:
    layout, contract, data = dl.convert_v1(spec())
    table = layout.widgets[7]
    assert [(c.label, c.path, c.format) for c in table.columns] == [
        ("Month", "c0", "text"), ("Revenue.total[EUR]", "c1", "number"),
        ("Orders", "c2", "number")]
    assert data["w7"] == [{"c0": "Jan", "c1": 10.5, "c2": 3},
                          {"c0": "Feb", "c1": None, "c2": 4},
                          {"c0": "Mar", "c1": 12, "c2": None}]
    item = contract["properties"]["w7"]
    assert item["type"] == "array" and item["maxItems"] == 2000
    assert item["items"]["additionalProperties"] is False
    assert item["items"]["required"] == ["c0", "c1", "c2"]
    assert item["items"]["properties"]["c0"] == {
        "type": ["number", "string", "null"], "maxLength": 200}
    assert resolve(data, "w7[1].c2") == (True, 4)


def test_kpi_data_and_contract() -> None:
    _, contract, data = dl.convert_v1(spec())
    assert data["w5"] == {"value": 42.5, "delta": -1.5, "trend": [1, 2, 3]}
    assert data["w6"] == {"value": "On track"}
    kpi = contract["properties"]["w5"]
    assert kpi["required"] == ["value", "delta", "trend"]
    assert kpi["properties"]["value"] == {"type": ["number", "string"], "maxLength": 40}
    assert kpi["properties"]["delta"] == {"type": "number"}
    assert kpi["properties"]["trend"] == {
        "type": "array", "maxItems": 60, "items": {"type": "number"}}
    assert contract["properties"]["w6"]["required"] == ["value"]


def test_root_contract() -> None:
    _, contract, data = dl.convert_v1(spec())
    assert contract["type"] == "object" and contract["additionalProperties"] is False
    assert contract["required"] == [f"w{i}" for i in range(8)]
    assert sorted(data) == sorted(contract["required"])


def test_long_titles_and_names_are_cut_to_fit_and_stay_one_line() -> None:
    raw = spec()
    raw["title"] = "T" * 200
    raw["description"] = "line\n" * 399
    long_name = "n" * 200
    raw["widgets"][7]["data"] = {"columns": [long_name], "rows": [["a"]]}
    raw["widgets"][1]["data"] = {"columns": ["   " + "x" * 197, "v"], "rows": [["a", 1]]}
    raw["widgets"][1]["x"] = "   " + "x" * 197
    raw["widgets"][1]["y"] = ["v"]
    layout, contract, data = dl.convert_v1(raw)
    assert len(layout.title) == 120
    assert layout.description is not None and len(layout.description) <= 300
    assert "\n" not in layout.description
    assert layout.widgets[7].columns[0].label == "n" * 120
    assert validate(contract, data) == []


def test_a_column_name_that_cuts_to_blank_gets_a_fixed_label() -> None:
    raw = spec()
    raw["widgets"][7]["data"] = {"columns": [" " * 150 + "x"], "rows": []}
    layout, _, _ = dl.convert_v1(raw)
    assert layout.widgets[7].columns[0].label == "Column 1"


def test_an_empty_table_converts() -> None:
    raw = spec()
    raw["widgets"][7]["data"] = {"columns": ["a", "b"], "rows": []}
    layout, contract, data = dl.convert_v1(raw)
    assert data["w7"] == []
    assert validate(contract, data) == []


def test_a_spec_the_chat_would_refuse_is_refused() -> None:
    raw = spec()
    raw["widgets"][0]["x"] = "not a column"
    with pytest.raises(ValueError) as info:
        dl.convert_v1(raw)
    assert str(info.value) == "widgets[0].x: not a column of data"


def test_too_many_columns_in_all_is_a_fixed_refusal() -> None:
    columns = [f"c{i}" for i in range(20)]
    table = {"type": "table", "title": "T",
             "data": {"columns": columns, "rows": [list(range(20))]}}
    raw = v1.as_json(v1.validate_spec({"title": "Big", "widgets": [table] * 12}))
    with pytest.raises(ValueError) as info:
        dl.convert_v1(raw)
    assert str(info.value) == "contract: more than 200 properties"
