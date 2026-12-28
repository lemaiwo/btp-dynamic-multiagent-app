"""A JSON schema subset enforced in full. Standard library only.

Moved from ``agents/invoke_config.py`` (which re-exports it and keeps every
text of the invoke API's ``result_schema`` byte for byte) so a dashboard's
data contract (``agents/webchat/``) is read by the same code.

Why a subset of our own and not ``jsonschema``: that package is in the
virtualenv only as a dependency of ``mcp``, not pinned by this app, and a
keyword the validator does not enforce would be a promise nothing keeps. So a
schema is refused at save when it uses any keyword outside the subset below,
and the subset is enforced in full:

    type (one name or a list of names: object, array, string, integer,
    number, boolean, null), properties, required, additionalProperties
    (a boolean or a schema), items (one schema), enum (scalars), minLength,
    maxLength, minimum, maximum, minItems, maxItems.

Annotations are allowed and ignored: title, description, $schema, $id,
$comment, examples, default, format (an annotation in JSON Schema 2020-12 as
well). The root must be ``type: object``. A refusal names the field and the
rule, never a value of the schema or of the checked data.

A dashboard's **data contract** (``check_contract``) is that subset plus caps,
because the data an agent hands in against it is stored and drawn: every list
declares ``maxItems`` of at most 2,000, every text ``maxLength`` of at most
4,000, at most 6 levels, 200 properties and 32,000 characters. ``walk`` and
``types_of`` read a checked schema for the layout's binding checks.
"""

from __future__ import annotations

import json
import math
from typing import Any

MAX_SCHEMA_CHARS = 32_000
MAX_SCHEMA_DEPTH = 10
MAX_PROBLEMS = 20

CONTRACT_FIELD = "contract"
MAX_CONTRACT_CHARS = 32_000
MAX_CONTRACT_DEPTH = 6
MAX_CONTRACT_PROPERTIES = 200
MAX_CONTRACT_ITEMS = 2_000
MAX_CONTRACT_TEXT = 4_000

_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})
_KEYWORDS = frozenset({
    "type", "properties", "required", "additionalProperties", "items", "enum",
    "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems",
})
_ANNOTATIONS = frozenset({
    "title", "description", "$schema", "$id", "$comment", "examples", "default", "format",
})
SUPPORTED_SUBSET = (
    "type, properties, required, additionalProperties, items, enum, minLength, "
    "maxLength, minimum, maximum, minItems, maxItems"
)


class SchemaError(ValueError):
    """A refused schema. The text names the field and the rule only."""


class _Refusal:
    """Builds the refusals of one field (``<field>: <rule>``)."""

    def __init__(self, field: str) -> None:
        self.field = field

    def __call__(self, rule: str) -> SchemaError:
        return SchemaError(f"{self.field}: {rule}")


def _check_node(node: Any, depth: int, error: _Refusal, max_depth: int) -> None:
    if depth > max_depth:
        raise error(f"nested deeper than {max_depth} levels")
    if isinstance(node, bool):
        return  # true / false are schemas too
    if not isinstance(node, dict):
        raise error("every schema must be an object or a boolean")
    for key in node:
        if key not in _KEYWORDS and key not in _ANNOTATIONS:
            raise error(
                f"uses a keyword outside the supported subset ({SUPPORTED_SUBSET})"
            )
    if "type" in node:
        kinds = node["type"] if isinstance(node["type"], list) else [node["type"]]
        if not kinds or not all(isinstance(k, str) and k in _TYPES for k in kinds):
            raise error("type must name JSON types")
    if "properties" in node:
        props = node["properties"]
        if not isinstance(props, dict):
            raise error("properties must be an object")
        for sub in props.values():
            _check_node(sub, depth + 1, error, max_depth)
    if "required" in node:
        req = node["required"]
        if not isinstance(req, list) or not all(isinstance(r, str) for r in req):
            raise error("required must be a list of property names")
    if "additionalProperties" in node:
        _check_node(node["additionalProperties"], depth + 1, error, max_depth)
    if "items" in node:
        _check_node(node["items"], depth + 1, error, max_depth)
    if "enum" in node:
        enum = node["enum"]
        if (not isinstance(enum, list) or not enum or not all(
                v is None or isinstance(v, (str, int, float, bool)) for v in enum)):
            raise error("enum must be a non-empty list of scalar values")
    for key in ("minLength", "maxLength", "minItems", "maxItems"):
        if key in node and (isinstance(node[key], bool) or not isinstance(node[key], int)
                            or node[key] < 0):
            raise error(f"{key} must be a non-negative integer")
    for key in ("minimum", "maximum"):
        if key in node and (isinstance(node[key], bool)
                            or not isinstance(node[key], (int, float))
                            or not math.isfinite(node[key])):
            raise error(f"{key} must be a number")


def check_schema(value: Any, field: str = "result_schema", *,
                 max_depth: int = MAX_SCHEMA_DEPTH) -> dict[str, Any] | None:
    """The schema as it is stored (unchanged), or ``None`` for none.
    ``SchemaError`` (``<field>: <rule>``) for a schema outside the subset."""
    error = _Refusal(field)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise error("must be an object")
    if len(json.dumps(value)) > MAX_SCHEMA_CHARS:
        raise error(f"longer than {MAX_SCHEMA_CHARS} characters")
    if value.get("type") != "object":
        raise error('the root must have "type": "object"')
    _check_node(value, 0, error, max_depth)
    return value


# ---------------------------------------------------------------------------
# The data contract of a dashboard
# ---------------------------------------------------------------------------
def _kinds(node: dict[str, Any]) -> list[Any]:
    kind = node.get("type")
    return kind if isinstance(kind, list) else [kind]


def _check_caps(node: Any, error: _Refusal, counted: list[int]) -> None:
    """The contract's caps over a schema ``_check_node`` accepted."""
    if not isinstance(node, dict):
        return  # a boolean schema
    # A node that names no type (and lists no enum values) allows a list and
    # a text too: it needs both caps.
    kinds = _kinds(node) if "type" in node or "enum" in node else ["array", "string"]
    if "array" in kinds and node.get("maxItems", MAX_CONTRACT_ITEMS + 1) > MAX_CONTRACT_ITEMS:
        raise error(f"every list needs maxItems of at most {MAX_CONTRACT_ITEMS:,}")
    if "string" in kinds and node.get("maxLength", MAX_CONTRACT_TEXT + 1) > MAX_CONTRACT_TEXT:
        raise error(f"every text needs maxLength of at most {MAX_CONTRACT_TEXT:,}")
    props = node.get("properties") or {}
    counted[0] += len(props)
    if counted[0] > MAX_CONTRACT_PROPERTIES:
        raise error(f"more than {MAX_CONTRACT_PROPERTIES} properties")
    for sub in props.values():
        _check_caps(sub, error, counted)
    if "additionalProperties" in node:
        _check_caps(node["additionalProperties"], error, counted)
    if "items" in node:
        _check_caps(node["items"], error, counted)


def check_contract(value: Any) -> dict[str, Any]:
    """The contract as it is stored (unchanged). ``SchemaError``
    (``contract: <rule>``) for one outside the subset or its caps."""
    error = _Refusal(CONTRACT_FIELD)
    if not isinstance(value, dict) or value.get("type") != "object":
        raise error("must be an object schema")
    try:
        size = len(json.dumps(value))
    except RecursionError:
        raise error(f"nested deeper than {MAX_CONTRACT_DEPTH} levels") from None
    except (TypeError, ValueError):
        raise error("must be an object schema") from None
    if size > MAX_CONTRACT_CHARS:
        raise error(f"longer than {MAX_CONTRACT_CHARS:,} characters")
    try:
        check_schema(value, CONTRACT_FIELD, max_depth=MAX_CONTRACT_DEPTH)
        _check_caps(value, error, [0])
    except RecursionError:
        raise error(f"nested deeper than {MAX_CONTRACT_DEPTH} levels") from None
    return value


def walk(schema: Any, steps: list[str | int]) -> dict[str, Any] | None:
    """The schema node a parsed binding (``agents.json_paths.parse_binding``)
    reaches: ``properties[key]`` for a key, ``items`` for an index. ``None``
    when that node is absent or is no schema object (a boolean schema says
    nothing a layout could check)."""
    node = schema
    for step in steps:
        if not isinstance(node, dict):
            return None
        if isinstance(step, bool):
            return None
        if isinstance(step, int):
            node = node.get("items")
        elif isinstance(step, str):
            props = node.get("properties")
            node = props.get(step) if isinstance(props, dict) else None
        else:
            return None
    return node if isinstance(node, dict) else None


def _json_type(value: Any) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return None


def types_of(node: Any) -> set[str]:
    """The JSON types a schema node allows: its ``type`` (a name or a list),
    else the types of its ``enum`` values; empty when it says neither."""
    if not isinstance(node, dict):
        return set()
    if "type" in node:
        return {k for k in _kinds(node) if isinstance(k, str) and k in _TYPES}
    enum = node.get("enum")
    if isinstance(enum, list):
        return {t for t in map(_json_type, enum) if t is not None}
    return set()


# ---------------------------------------------------------------------------
# Validation of data against a checked schema
# ---------------------------------------------------------------------------
def _type_of(value: Any) -> set[str]:
    if value is None:
        return {"null"}
    if isinstance(value, bool):
        return {"boolean"}
    if isinstance(value, int):
        return {"integer", "number"}
    if isinstance(value, float):
        return {"integer", "number"} if value.is_integer() else {"number"}
    if isinstance(value, str):
        return {"string"}
    if isinstance(value, list):
        return {"array"}
    if isinstance(value, dict):
        return {"object"}
    return set()


def _same(a: Any, b: Any) -> bool:
    """Enum equality that does not take True for 1."""
    return type(a) is type(b) and a == b or (
        not isinstance(a, bool) and not isinstance(b, bool)
        and isinstance(a, (int, float)) and isinstance(b, (int, float)) and a == b
    )


def validate(schema: Any, value: Any, path: str = "$") -> list[str]:
    """The problems of ``value`` against ``schema`` (a checked schema), as
    ``"<path>: <rule>"`` lines; empty when valid. A path is built from the
    schema's own property names and array positions; a property the schema
    does not allow is reported without its name."""
    problems: list[str] = []
    _validate(schema, value, path, problems)
    return problems[:MAX_PROBLEMS]


def _validate(schema: Any, value: Any, path: str, problems: list[str]) -> None:
    if len(problems) >= MAX_PROBLEMS:
        return
    if schema is True:
        return
    if schema is False:
        problems.append(f"{path}: no value is allowed here")
        return
    if not isinstance(schema, dict):
        return
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not _type_of(value) & set(kinds):
            problems.append(f"{path}: must be of type {' or '.join(kinds)}")
            return
    if "enum" in schema and not any(_same(value, v) for v in schema["enum"]):
        problems.append(f"{path}: must be one of the allowed values")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            problems.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            problems.append(f"{path}: longer than {schema['maxLength']} characters")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path}: below the minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{path}: above the maximum {schema['maximum']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            problems.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            problems.append(f"{path}: more than {schema['maxItems']} items")
        if "items" in schema:
            for index, item in enumerate(value):
                _validate(schema["items"], item, f"{path}[{index}]", problems)
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for name in schema.get("required") or []:
            if name not in value:
                problems.append(f"{path}.{name}: is required")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                _validate(props[key], item, f"{path}.{key}", problems)
            elif extra is False:
                problems.append(f"{path}: has a property the schema does not allow")
            elif isinstance(extra, dict):
                _validate(extra, item, f"{path}.*", problems)
