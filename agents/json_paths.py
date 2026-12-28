"""Paths into JSON data. Standard library only.

Two readers live here:

* ``get_path`` is the lenient reader of the workflow step kinds (moved
  unchanged from ``agents/step_kinds.py``, which re-exports it): ``a.b[0].c``,
  negative indexes, a digit key into a list, whitespace around a key. Its
  behaviour is what stored workflows rely on, so it does not change.
* A **binding** is the stricter grammar of a dashboard widget
  (``agents/webchat/dashboard_layout.py``)::

      name(.name|[n])*     name = [A-Za-z_][A-Za-z0-9_]{0,63}
                           n    = 0 or [1-9][0-9]{0,3}
                           at most 200 characters

  A binding is written by a model and stored, then resolved in the browser
  (``static/chat/paths.js``) against data an agent handed in. The grammar is
  closed so that both sides read it the same way: no negative index, no digit
  key into a list, nothing but ASCII. ``resolve`` walks only what a binding
  names: an own key of an object, an index of a list. The browser's copy must
  not walk an object's prototype (``__proto__``, ``constructor``); the case
  table ``tests/fixtures/json_paths_cases.json`` holds both to the same
  answers.

A refused binding is a ``ValueError`` with one fixed text that never repeats
the path.
"""

from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------------------
# The workflows' reader (unchanged)
# ---------------------------------------------------------------------------
_PATH_TOKEN = re.compile(r"\[(-?\d+)\]|([^.\[\]]+)")


def get_path(data: Any, path: str) -> tuple[bool, Any]:
    """Resolve ``a.b[0].c`` against nested dicts/lists.

    Returns ``(found, value)`` so a missing key and a present ``null`` can be
    told apart. An empty path is the whole document.
    """
    path = (path or "").strip()
    if not path:
        return True, data
    current = data
    for match in _PATH_TOKEN.finditer(path):
        index, key = match.group(1), match.group(2)
        if index is not None:
            if not isinstance(current, list):
                return False, None
            i = int(index)
            if not -len(current) <= i < len(current):
                return False, None
            current = current[i]
        else:
            key = key.strip()
            if isinstance(current, dict):
                if key not in current:
                    return False, None
                current = current[key]
            elif isinstance(current, list) and key.isdigit():
                i = int(key)
                if i >= len(current):
                    return False, None
                current = current[i]
            else:
                return False, None
    return True, current


# ---------------------------------------------------------------------------
# Dashboard bindings
# ---------------------------------------------------------------------------
MAX_BINDING_CHARS = 200

_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,63}"
_INDEX = r"\[(?:0|[1-9][0-9]{0,3})\]"
BINDING_RE = re.compile(rf"{_NAME}(?:\.{_NAME}|{_INDEX})*")
_STEP = re.compile(rf"\.?({_NAME})|\[([0-9]+)\]")

INVALID_PATH = "not a valid path"


def parse_binding(path: Any) -> list[str | int]:
    """The steps of a binding: a ``str`` per key, an ``int`` per index.
    ``ValueError`` (fixed text) for anything that is not a binding."""
    if (not isinstance(path, str) or len(path) > MAX_BINDING_CHARS
            or BINDING_RE.fullmatch(path) is None):
        raise ValueError(INVALID_PATH)
    steps: list[str | int] = []
    for match in _STEP.finditer(path):
        key, index = match.group(1), match.group(2)
        steps.append(key if key is not None else int(index))
    return steps


def _walk(data: Any, steps: list[Any]) -> tuple[bool, Any]:
    current = data
    for step in steps:
        if isinstance(step, bool):
            return False, None
        if isinstance(step, int):
            if not isinstance(current, list) or not 0 <= step < len(current):
                return False, None
            current = current[step]
        elif isinstance(step, str):
            if not isinstance(current, dict) or step not in current:
                return False, None
            current = current[step]
        else:
            return False, None
    return True, current


def resolve(data: Any, path: str | list[str | int]) -> tuple[bool, Any]:
    """``(found, value)`` of a binding in ``data``; never raises. ``path`` is
    the binding's text or the steps ``parse_binding`` gave. A path that is no
    binding, or steps of another form (a negative index), find nothing.

    A list of steps is trusted to come from ``parse_binding`` (only its first
    step is checked to be a key): build it there, never by hand, or a step
    outside the grammar (a key with a dot, an index past 9,999) is walked as
    given."""
    if isinstance(path, list):
        if not path or not isinstance(path[0], str):
            return False, None
        return _walk(data, path)
    try:
        steps = parse_binding(path)
    except ValueError:
        return False, None
    return _walk(data, steps)
