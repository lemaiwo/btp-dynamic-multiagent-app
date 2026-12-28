"""The one reading of an agent's invoke settings. Standard library only.

Storage (``agents/db.py``) and the invoke API (``agents/invoke.py``) both call
this module, so neither accepts what the other refuses. Two settings live on
``AgentConfig``:

* ``invoke_limits_json``: what the invoke API accepts as attachments,
  ``{"media_types": [...], "max_file_bytes": n, "max_files": n,
  "max_pdf_pages": n}``. Every key is optional and falls back to its default;
  unknown keys are dropped. A media type is one of the three this module can
  recognise by its magic bytes (PNG, JPEG, PDF): a type it cannot sniff could
  only be taken on the client's word.
* ``result_schema_json``: the JSON schema ``submit_result`` checks the
  agent's structured result against.

The schema subset and its validator live in ``agents/json_schema_subset.py``
(a dashboard's data contract uses them too); this module re-exports them and
its refusals keep the field name ``result_schema``. Why a subset of our own and
not ``jsonschema``, and which keywords it holds: see that module. A refusal
names the rule, never a value of the schema or of the result.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from agents.json_schema_subset import (  # noqa: F401  (re-exported)
    _ANNOTATIONS,
    _KEYWORDS,
    MAX_PROBLEMS,
    MAX_SCHEMA_CHARS,
    MAX_SCHEMA_DEPTH,
    SUPPORTED_SUBSET,
    SchemaError,
    check_schema,
    validate,
)

PNG = "image/png"
JPEG = "image/jpeg"
PDF = "application/pdf"
SNIFFABLE_MEDIA_TYPES = (PNG, JPEG, PDF)

DEFAULT_MEDIA_TYPES: tuple[str, ...] = (PNG, JPEG, PDF)
DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_FILES = 5
DEFAULT_MAX_PDF_PAGES = 20

# Ceilings an admin cannot raise: the attachments are held in memory for the
# whole run, and a model provider refuses far larger documents anyway.
CEILING_MAX_FILE_BYTES = 25 * 1024 * 1024
CEILING_MAX_FILES = 10
CEILING_MAX_PDF_PAGES = 100

LIMIT_KEYS = ("media_types", "max_file_bytes", "max_files", "max_pdf_pages")


class InvokeConfigError(ValueError):
    """A refused setting. The text names the field and the rule only."""


@dataclass(frozen=True)
class InvokeLimits:
    media_types: tuple[str, ...] = DEFAULT_MEDIA_TYPES
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_files: int = DEFAULT_MAX_FILES
    max_pdf_pages: int = DEFAULT_MAX_PDF_PAGES


def _count(value: Any, ceiling: int) -> int | None:
    """A positive integer no larger than ``ceiling`` (a bool is no integer)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= ceiling else None


def clean_limits(value: Any) -> dict[str, Any] | None:
    """The limits object as stored: unknown keys dropped, every known key
    checked; ``None`` for no object. ``InvokeConfigError`` for a value that
    is not allowed (the text names the key and the rule)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InvokeConfigError("invoke_limits: must be an object")
    out: dict[str, Any] = {}
    if "media_types" in value:
        types = value["media_types"]
        if (not isinstance(types, list) or not types
                or not all(isinstance(t, str) and t in SNIFFABLE_MEDIA_TYPES for t in types)):
            raise InvokeConfigError(
                "invoke_limits.media_types: must be a non-empty list of "
                f"{', '.join(SNIFFABLE_MEDIA_TYPES)}"
            )
        out["media_types"] = list(dict.fromkeys(types))
    for key, ceiling in (("max_file_bytes", CEILING_MAX_FILE_BYTES),
                         ("max_files", CEILING_MAX_FILES),
                         ("max_pdf_pages", CEILING_MAX_PDF_PAGES)):
        if key in value:
            number = _count(value[key], ceiling)
            if number is None:
                raise InvokeConfigError(
                    f"invoke_limits.{key}: must be an integer from 1 to {ceiling}"
                )
            out[key] = number
    return out


def parse_limits(raw: str | None) -> InvokeLimits:
    """The limits of a stored row, each key falling back to its default when
    absent or not valid (a row written by hand never widens a ceiling)."""
    if not raw:
        return InvokeLimits()
    try:
        data = json.loads(raw)
    except ValueError:
        return InvokeLimits()
    if not isinstance(data, dict):
        return InvokeLimits()
    types = data.get("media_types")
    media = DEFAULT_MEDIA_TYPES
    if (isinstance(types, list) and types
            and all(isinstance(t, str) and t in SNIFFABLE_MEDIA_TYPES for t in types)):
        media = tuple(dict.fromkeys(types))
    return InvokeLimits(
        media_types=media,
        max_file_bytes=_count(data.get("max_file_bytes"), CEILING_MAX_FILE_BYTES)
        or DEFAULT_MAX_FILE_BYTES,
        max_files=_count(data.get("max_files"), CEILING_MAX_FILES) or DEFAULT_MAX_FILES,
        max_pdf_pages=_count(data.get("max_pdf_pages"), CEILING_MAX_PDF_PAGES)
        or DEFAULT_MAX_PDF_PAGES,
    )


def loads_or_none(raw: str | None) -> Any:
    """A stored JSON column for an answer; ``None`` when empty or malformed."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# result_schema
# ---------------------------------------------------------------------------
def check_result_schema(value: Any) -> dict[str, Any] | None:
    """The schema as it is stored (unchanged), or ``None`` for none.
    ``InvokeConfigError`` for a schema outside the subset."""
    try:
        return check_schema(value, "result_schema")
    except SchemaError as exc:
        raise InvokeConfigError(str(exc)) from None
