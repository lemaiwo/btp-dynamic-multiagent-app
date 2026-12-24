"""Turn-scoped preview declarations (``agents/connectors/activity.py``): a
connector type whose tool names come from a server (``mcp``) declares them for
its own turn, never for the process."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.connectors import activity as ca  # noqa: E402
from agents.registry import _short_tool_output  # noqa: E402
from agents.run_activity import redact_args  # noqa: E402


def _mcp_line(content: Any) -> str | None:
    if isinstance(content, dict) and isinstance(content.get("mcp_tool"), str):
        n = content["arguments"]
        return f"{content['mcp_tool']}: {n} argument{'' if n == 1 else 's'}"
    return None


def _declared(slug: str, *names: str) -> ca.TurnActivities:
    acts = ca.TurnActivities()
    for name in names:
        acts.declare(f"{slug}_{name}", ca.ToolActivity(name, summary=_mcp_line,
                                                       keep_return=True,
                                                       dropped_args=ca.EVERY_ARG))
    return acts


def _answer(name: str, n: int) -> dict[str, Any]:
    return {"mcp_tool": name, "arguments": n, "result": "SERVER-TEXT"}


async def test_two_users_turns_never_see_each_others_names():
    before = dict(ca._REGISTRY)
    seen: dict[str, Any] = {}
    alice_in, bob_in = asyncio.Event(), asyncio.Event()

    async def turn(who: str, mine: str, other: str, here: asyncio.Event,
                   there: asyncio.Event) -> None:
        with ca.scoped(_declared("docs", mine)):
            here.set()
            await there.wait()  # both turns are live at once
            seen[who] = (ca.activity_summary(f"docs_{mine}", _answer(mine, 2)),
                         ca.activity_summary(f"docs_{other}", _answer(other, 2)),
                         ca.is_connector_tool(f"docs_{other}"))

    await asyncio.gather(turn("alice", "search", "fetch_page", alice_in, bob_in),
                         turn("bob", "fetch_page", "search", bob_in, alice_in))
    assert seen["alice"] == ("search: 2 arguments", None, False)
    assert seen["bob"] == ("fetch_page: 2 arguments", None, False)
    assert ca._REGISTRY == before
    assert ca.activity_summary("docs_search", _answer("search", 2)) is None


async def test_an_admin_agents_tool_named_like_a_connector_tool_keeps_its_preview():
    result = SimpleNamespace(tool_name="docs_search", content={"hits": ["SERVER-TEXT"]})
    normal = _short_tool_output(result)
    args = {"q": "secret words"}
    with ca.scoped(_declared("docs", "search")):
        pass
    # After (and outside) the turn that declared the name: the normal preview.
    assert _short_tool_output(result) == normal and "SERVER-TEXT" in normal
    assert redact_args("docs_search", args) == args

    async def other_turn() -> tuple[str, Any]:
        with ca.scoped(_declared("mail", "search")):
            return _short_tool_output(result), redact_args("docs_search", args)

    assert await other_turn() == (normal, args)


async def test_the_mcp_line_is_the_tool_name_and_the_argument_count():
    with ca.scoped(_declared("docs", "search")):
        out = _short_tool_output(SimpleNamespace(tool_name="docs_search",
                                                 content=_answer("search", 1)))
        shown = redact_args("docs_search", {"q": "secret words", "top": 5})
        error = _short_tool_output(SimpleNamespace(
            tool_name="docs_search", content={"error": {"code": "who", "message": "x"}}))
    assert out == "search: 1 argument" and "SERVER-TEXT" not in out
    assert shown == {"q": "<12 chars>", "top": "<1 chars>"}
    assert error == "error: provider_error"


def test_a_turn_declares_at_most_its_cap_and_never_replaces_a_name():
    acts = ca.TurnActivities()
    first = ca.ToolActivity("a", summary=lambda _c: "first")
    acts.declare("x_a", first)
    acts.declare("x_a", ca.ToolActivity("a", summary=lambda _c: "second"))
    assert acts.get("x_a") is first
    for i in range(ca.MAX_TURN_NAMES + 10):
        acts.declare(f"x_t{i}", first)
    assert len(acts) == ca.MAX_TURN_NAMES
    acts.declare("x_bad name", first)
    assert acts.get("x_bad name") is None
