"""``agents/json_schema_subset.py``: the schema subset of the invoke API
(moved from ``agents/invoke_config.py``, its texts unchanged), the caps of a
dashboard's data contract, and the two readers ``walk`` and ``types_of``.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_json_schema_subset.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents import invoke_config  # noqa: E402
from agents import json_schema_subset as subset  # noqa: E402
from agents.json_schema_subset import (  # noqa: E402
    SchemaError,
    check_contract,
    check_schema,
    types_of,
    walk,
)


def obj(**props: Any) -> dict[str, Any]:
    return {"type": "object", "properties": props}


def text(n: int = 10) -> dict[str, Any]:
    return {"type": "string", "maxLength": n}


def array(items: Any, n: int = 10) -> dict[str, Any]:
    return {"type": "array", "maxItems": n, "items": items}


# ---------------------------------------------------------------------------
# The move: invoke_config keeps every name and text
# ---------------------------------------------------------------------------
def test_invoke_config_re_exports_the_moved_names():
    assert invoke_config.validate is subset.validate
    assert invoke_config.SUPPORTED_SUBSET == subset.SUPPORTED_SUBSET
    assert invoke_config.MAX_SCHEMA_CHARS == 32_000
    assert invoke_config.MAX_SCHEMA_DEPTH == 10


@pytest.mark.parametrize(("schema", "message"), [
    (["x"], "result_schema: must be an object"),
    ({"type": "array"}, 'result_schema: the root must have "type": "object"'),
    ({"type": "object", "x": 1},
     "result_schema: uses a keyword outside the supported subset (type, properties, required, "
     "additionalProperties, items, enum, minLength, maxLength, minimum, maximum, minItems, "
     "maxItems)"),
    ({"type": "object", "properties": {"a": {"type": "date"}}},
     "result_schema: type must name JSON types"),
    ({"type": "object", "properties": []}, "result_schema: properties must be an object"),
    ({"type": "object", "required": "a"},
     "result_schema: required must be a list of property names"),
    ({"type": "object", "properties": {"a": {"enum": []}}},
     "result_schema: enum must be a non-empty list of scalar values"),
    ({"type": "object", "properties": {"a": {"maxLength": -1}}},
     "result_schema: maxLength must be a non-negative integer"),
    ({"type": "object", "properties": {"a": {"minimum": "1"}}},
     "result_schema: minimum must be a number"),
    ({"type": "object", "properties": {"a": 3}},
     "result_schema: every schema must be an object or a boolean"),
    ({"type": "object", "description": "x" * 32_001},
     "result_schema: longer than 32000 characters"),
])
def test_the_invoke_texts_are_unchanged(schema, message):
    with pytest.raises(invoke_config.InvokeConfigError) as refused:
        invoke_config.check_result_schema(schema)
    assert str(refused.value) == message
    with pytest.raises(SchemaError) as again:
        check_schema(schema)
    assert str(again.value) == message


def test_the_invoke_depth_is_still_ten():
    node: Any = {"type": "string"}
    for _ in range(11):
        node = {"type": "object", "properties": {"a": node}}
    with pytest.raises(invoke_config.InvokeConfigError) as refused:
        invoke_config.check_result_schema(node)
    assert str(refused.value) == "result_schema: nested deeper than 10 levels"


def test_check_schema_names_its_field_and_returns_the_schema_unchanged():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    assert check_schema(schema) is schema
    assert check_schema(None) is None
    with pytest.raises(SchemaError) as refused:
        check_schema({"type": "object", "x": 1}, field="other")
    assert str(refused.value).startswith("other: uses a keyword")


def test_a_schema_error_is_a_value_error():
    assert issubclass(SchemaError, ValueError)
    assert issubclass(invoke_config.InvokeConfigError, ValueError)


# ---------------------------------------------------------------------------
# check_contract
# ---------------------------------------------------------------------------
GOOD = obj(
    title=text(120),
    count={"type": "integer"},
    rows=array(obj(name=text(40), value={"type": ["number", "null"]}), 2000),
    flag={"type": "boolean"},
    kind={"enum": ["a", "b"]},
)


def test_a_good_contract_is_returned_unchanged():
    assert check_contract(GOOD) is GOOD


@pytest.mark.parametrize(("contract", "message"), [
    (None, "contract: must be an object schema"),
    ([], "contract: must be an object schema"),
    ("x", "contract: must be an object schema"),
    ({"type": "array", "maxItems": 3}, "contract: must be an object schema"),
    ({"type": ["object", "null"]}, "contract: must be an object schema"),
    ({"properties": {}}, "contract: must be an object schema"),
    (obj(a={"type": "array"}), "contract: every list needs maxItems of at most 2,000"),
    (obj(a={"type": "array", "maxItems": 2001}),
     "contract: every list needs maxItems of at most 2,000"),
    (obj(a={"type": ["array", "null"], "items": text()}),
     "contract: every list needs maxItems of at most 2,000"),
    (obj(a={"type": "array", "maxItems": True}),
     "contract: maxItems must be a non-negative integer"),
    (obj(a={"type": "string"}), "contract: every text needs maxLength of at most 4,000"),
    (obj(a={"type": "string", "maxLength": 4001}),
     "contract: every text needs maxLength of at most 4,000"),
    (obj(a={"type": ["string", "number"]}),
     "contract: every text needs maxLength of at most 4,000"),
    (obj(a=array({"type": "string"})),
     "contract: every text needs maxLength of at most 4,000"),
    ({"type": "object", "additionalProperties": {"type": "string"}},
     "contract: every text needs maxLength of at most 4,000"),
    ({"type": "object", "x": 1},
     "contract: uses a keyword outside the supported subset (type, properties, required, "
     "additionalProperties, items, enum, minLength, maxLength, minimum, maximum, minItems, "
     "maxItems)"),
    (obj(a={"type": "date"}), "contract: type must name JSON types"),
    ({"type": "object", "required": "a"}, "contract: required must be a list of property names"),
])
def test_check_contract_refusals(contract, message):
    with pytest.raises(SchemaError) as refused:
        check_contract(contract)
    assert str(refused.value) == message


def _nested(levels: int) -> dict[str, Any]:
    node: Any = {"type": "integer"}
    for _ in range(levels):
        node = obj(a=node)
    return node


def test_the_contract_depth_is_six():
    assert check_contract(_nested(6))
    with pytest.raises(SchemaError) as refused:
        check_contract(_nested(7))
    assert str(refused.value) == "contract: nested deeper than 6 levels"


def test_lists_count_as_a_level():
    node: Any = {"type": "integer"}
    for _ in range(5):
        node = array(node)
    assert check_contract(obj(a=node))
    with pytest.raises(SchemaError) as refused:
        check_contract(obj(a=array(node)))
    assert str(refused.value) == "contract: nested deeper than 6 levels"


def test_at_most_200_properties_in_all():
    two_hundred = obj(**{f"p{i}": {"type": "integer"} for i in range(100)},
                      sub=obj(**{f"q{i}": {"type": "integer"} for i in range(99)}))
    assert check_contract(two_hundred)
    one_more = obj(**{f"p{i}": {"type": "integer"} for i in range(100)},
                   sub=obj(**{f"q{i}": {"type": "integer"} for i in range(100)}))
    with pytest.raises(SchemaError) as refused:
        check_contract(one_more)
    assert str(refused.value) == "contract: more than 200 properties"


def test_at_most_32000_characters():
    contract = {"type": "object", "description": "d" * 31_950}
    assert check_contract(contract)
    with pytest.raises(SchemaError) as refused:
        check_contract({"type": "object", "description": "d" * 32_000})
    assert str(refused.value) == "contract: longer than 32,000 characters"


def test_a_long_key_is_never_echoed():
    key = "K" * 20_000
    for contract in (obj(**{key: {"type": "string"}}),
                     obj(**{key: {"type": "array"}}),
                     obj(**{key: {"bogus": 1}}),
                     {"type": "object", "properties": {key: {"type": "integer"}},
                      "description": "d" * 20_000}):
        with pytest.raises(SchemaError) as refused:
            check_contract(contract)
        assert "KKK" not in str(refused.value)
        assert len(str(refused.value)) < 200


def test_an_unserialisable_value_is_refused_without_a_crash():
    with pytest.raises(SchemaError) as refused:
        check_contract({"type": "object", "default": {1, 2}})
    assert str(refused.value) == "contract: must be an object schema"


def test_boolean_schemas_need_no_caps():
    assert check_contract({"type": "object", "additionalProperties": False,
                           "properties": {"a": True}})


# ---------------------------------------------------------------------------
# walk and types_of
# ---------------------------------------------------------------------------
def test_walk_follows_keys_and_indexes():
    assert walk(GOOD, []) is GOOD
    assert walk(GOOD, ["title"]) == text(120)
    assert walk(GOOD, ["rows"]) == GOOD["properties"]["rows"]
    assert walk(GOOD, ["rows", 0]) == GOOD["properties"]["rows"]["items"]
    assert walk(GOOD, ["rows", 1999, "name"]) == text(40)
    assert walk(GOOD, ["rows", 3, "value"]) == {"type": ["number", "null"]}


@pytest.mark.parametrize("steps", [
    ["nope"],
    ["title", "x"],
    ["title", 0],
    ["rows", "name"],
    ["rows", 0, "nope"],
    ["count", 0],
    [0],
])
def test_walk_answers_none_for_an_absent_node(steps):
    assert walk(GOOD, steps) is None


def test_walk_does_not_follow_additional_properties_or_boolean_schemas():
    schema = {"type": "object", "additionalProperties": {"type": "integer"},
              "properties": {"t": True, "l": {"type": "array", "items": True}}}
    assert walk(schema, ["other"]) is None
    assert walk(schema, ["t"]) is None
    assert walk(schema, ["l", 0]) is None
    assert walk(None, ["a"]) is None
    assert walk({"properties": []}, ["a"]) is None
    assert walk({"properties": {"a": text()}}, [True]) is None


def test_types_of_reads_a_type_a_list_or_an_enum():
    assert types_of({"type": "string"}) == {"string"}
    assert types_of({"type": ["number", "null"]}) == {"number", "null"}
    assert types_of({"enum": ["a", 1, 1.5, None, True]}) == {
        "string", "integer", "number", "null", "boolean"}
    assert types_of({"type": "integer", "enum": ["a"]}) == {"integer"}
    assert types_of({}) == set()
    assert types_of(None) == set()
    assert types_of(True) == set()
    assert types_of({"type": 3}) == set()


def test_the_module_imports_only_the_standard_library():
    source = (ROOT / "agents" / "json_schema_subset.py").read_text("utf-8")
    imports = [line.split()[1] for line in source.splitlines()
               if line.startswith(("import ", "from "))]
    assert all(name.split(".")[0] in {"__future__", "json", "math", "typing"}
               for name in imports)



# --- final fix round: untyped nodes and depth that recursion cannot reach ---

@pytest.mark.parametrize("node", [{}, {"maxItems": 10}, {"maxLength": 10}])
def test_a_node_without_a_type_needs_both_caps(node):
    with pytest.raises(SchemaError) as refused:
        check_contract(obj(a=node))
    assert str(refused.value) in (
        "contract: every list needs maxItems of at most 2,000",
        "contract: every text needs maxLength of at most 4,000")


def test_an_untyped_node_with_both_caps_or_an_enum_passes():
    assert check_contract(obj(a={"maxItems": 10, "maxLength": 10}))
    assert check_contract(obj(a={"enum": ["x", 1]}))


def test_a_contract_too_deep_for_recursion_is_the_fixed_refusal():
    node: Any = {"type": "integer"}
    for _ in range(5000):
        node = {"type": "object", "properties": {"a": node}}
    with pytest.raises(SchemaError) as refused:
        check_contract(node)
    assert str(refused.value) == "contract: nested deeper than 6 levels"
