"""``agents/json_paths.py``: the workflow path reader (moved unchanged from
``agents/step_kinds.py``) and the stricter grammar of a dashboard binding.

The case table ``tests/fixtures/json_paths_cases.json`` is shared with the
browser's ``static/chat/paths.js``: both must answer every case the same.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_json_paths.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents import json_paths, step_kinds  # noqa: E402
from agents.json_paths import (  # noqa: E402
    BINDING_RE,
    MAX_BINDING_CHARS,
    get_path,
    parse_binding,
    resolve,
)

CASES = json.loads((ROOT / "tests" / "fixtures" / "json_paths_cases.json").read_text("utf-8"))


def _id(case: dict) -> str:
    return case["note"] or case["path"][:40]


def test_the_case_table_is_large_enough_and_covers_both_answers():
    assert len(CASES) >= 40
    assert {c["valid"] for c in CASES} == {True, False}
    assert any(c["valid"] and c["found"] for c in CASES)
    assert any(c["valid"] and not c["found"] for c in CASES)
    for case in CASES:
        assert set(case) == {"note", "data", "path", "valid", "found", "value"}
        if not case["found"]:
            assert case["value"] is None
        if not case["valid"]:
            assert case["found"] is False


@pytest.mark.parametrize("case", CASES, ids=_id)
def test_parse_binding_follows_the_case_table(case):
    if case["valid"]:
        steps = parse_binding(case["path"])
        assert steps and isinstance(steps[0], str)
        assert BINDING_RE.fullmatch(case["path"])
    else:
        with pytest.raises(ValueError):
            parse_binding(case["path"])


@pytest.mark.parametrize("case", CASES, ids=_id)
def test_resolve_follows_the_case_table(case):
    found, value = resolve(case["data"], case["path"])
    assert found is case["found"]
    assert value == case["value"]
    if found:
        assert type(value) is type(case["value"])


def test_parse_binding_answers_keys_and_indexes_in_order():
    assert parse_binding("a.b[2].c") == ["a", "b", 2, "c"]
    assert parse_binding("x[0][10]") == ["x", 0, 10]
    assert parse_binding("_") == ["_"]
    assert parse_binding("a[9999]") == ["a", 9999]


@pytest.mark.parametrize("bad", [None, 3, ["a"], b"a", True])
def test_parse_binding_refuses_what_is_no_text(bad):
    with pytest.raises(ValueError):
        parse_binding(bad)


def test_a_refusal_never_echoes_the_path():
    secret = "secret_" + "x" * 30 + "-y"
    with pytest.raises(ValueError) as refused:
        parse_binding(secret)
    assert "secret" not in str(refused.value)
    assert str(refused.value) == "not a valid path"
    with pytest.raises(ValueError) as long_one:
        parse_binding("k" * (MAX_BINDING_CHARS + 1))
    assert str(long_one.value) == "not a valid path"


def test_resolve_takes_parsed_steps_too_and_never_raises():
    data = {"a": [{"b": 1}]}
    assert resolve(data, ["a", 0, "b"]) == (True, 1)
    assert resolve(data, ["a", -1, "b"]) == (False, None)
    assert resolve(data, ["a", True]) == (False, None)
    assert resolve(data, "a[-1].b") == (False, None)
    assert resolve(data, 17) == (False, None)
    assert resolve(data, "") == (False, None)


def test_resolve_does_not_take_a_digit_key_into_a_list():
    # get_path (the workflows') walks "a.0" into a list; a binding cannot.
    assert get_path({"a": [5]}, "a.0") == (True, 5)
    assert resolve({"a": [5]}, "a.0") == (False, None)
    assert resolve({"a": [5]}, ["a", "0"]) == (False, None)


def test_get_path_keeps_the_workflow_behaviour():
    data = {"a": {"b": [10, {"c": "hi"}]}, "n": 0, "z": None}
    assert get_path(data, "a.b[1].c") == (True, "hi")
    assert get_path(data, "a.b[-1].c") == (True, "hi")
    assert get_path(data, "a.b[-3]") == (False, None)
    assert get_path(data, "") == (True, data)
    assert get_path(data, "  a.b[0] ") == (True, 10)
    assert get_path(data, "a.b.1.c") == (True, "hi")
    assert get_path(data, "a.nope") == (False, None)


def test_step_kinds_re_exports_the_same_function():
    assert step_kinds.get_path is json_paths.get_path


def test_the_module_imports_only_the_standard_library():
    source = (ROOT / "agents" / "json_paths.py").read_text("utf-8")
    imports = [line.split()[1] for line in source.splitlines()
               if line.startswith(("import ", "from "))]
    assert all(name.split(".")[0] in {"__future__", "re", "typing"} for name in imports)
