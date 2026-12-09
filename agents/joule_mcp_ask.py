"""``ask_<slug>(question, conversation_id?)`` of the Joule Work MCP server.

One call runs ONE specialist straight (as the web chat runs ``admin:<name>``)
as the person who asks, and answers one text content: the JSON object
``{"answer", "conversation_id"}`` (also as ``structuredContent``).

**Identity.** The SDK runs the protocol handlers in the session manager's
task group, created in the lifespan's context (``agents/joule_mcp.py``), so
the request's contextvars are not visible here. :func:`ask` binds
``current_jwt``, ``current_principal``, ``current_claims`` and the tier
(``current_access``) from the validated :class:`~agents.joule_mcp.Caller` in
the handler's own task and resets them in it; the run inherits them (MCP
servers that forward the user's JWT, user-propagating destinations, the
agent register's identity). Without a principal, or without a JWT where
tokens are enforced, nothing runs: a fixed refusal, never a fallback to the
application's identity.

**Conversations.** History lives in an A2A-style in-memory store
(``agents.a2a._ConversationStore``, TTL ``A2A_CONTEXT_TTL``) keyed by the
principal and ``<slug>/<conversation_id>``: another user's id, or another
agent's, never reaches it. Per process, like the A2A store.

**What leaves.** Every refusal is a fixed text: a bad argument is named, its
value never; a failed run is the exception CLASS and a fixed sentence (an
httpx error's text names the URL as sent); an answer over
``MAX_RESULT_CHARS`` is ``result_too_large``, never cut (a cut answer would
read as complete).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from mcp import types

from agents import access, auth
from agents.a2a import _ConversationStore
from agents.nexus.context import calling_agent, nexus_run
from agents.shared import run_usage_limits
from agents.tool_results import result_chars

if TYPE_CHECKING:  # agents.joule_mcp imports this module
    from agents.joule_mcp import Caller, Offer

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 20_000
MAX_RESULT_CHARS = 60_000
CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ARGUMENTS = frozenset({"question", "conversation_id"})

USER_REQUIRED = "A signed-in user is required to ask an agent."
UNKNOWN_ARGUMENT = "Invalid arguments: only question and conversation_id are accepted."
RESULT_TOO_LARGE = (
    "result_too_large: the agent's answer is over 60,000 characters and was not "
    "returned. Ask for a shorter answer or a narrower question."
)

# History per (principal, "<slug>/<conversation_id>"); a slash never occurs
# in a conversation id, so the key cannot be forged across agents.
store = _ConversationStore()


def invalid_argument(name: str) -> str:
    """The refusal of a bad argument: its name, never its value."""
    return f"Invalid argument: {name}."


def run_failed(class_name: str) -> str:
    """A failed run, as ``agents/a2a.py`` answers one: the class only."""
    return (f"Agent error: {class_name} (the run failed; the details are in the "
            "application log)")


def _error(text: str) -> types.ServerResult:
    return types.ServerResult(types.CallToolResult(
        content=[types.TextContent(type="text", text=text)], isError=True,
    ))


def _check_arguments(arguments: Any) -> tuple[str, str | None] | str:
    """``(question, conversation_id)`` or the refusal text."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return UNKNOWN_ARGUMENT
    if any(key not in _ARGUMENTS for key in arguments):
        return UNKNOWN_ARGUMENT
    question = arguments.get("question")
    if (not isinstance(question, str) or not question.strip()
            or len(question) > MAX_QUESTION_CHARS):
        return invalid_argument("question")
    conversation_id = arguments.get("conversation_id")
    if conversation_id is not None and (
        not isinstance(conversation_id, str)
        or not CONVERSATION_ID_RE.fullmatch(conversation_id)
    ):
        return invalid_argument("conversation_id")
    return question, conversation_id


def _needs_jwt() -> bool:
    """Whether a run must carry the user's token: always where tokens are
    validated or enforced; only local development without any validator
    runs as ``local-dev`` with no token (as every other local path does)."""
    if auth.auth_enforced():
        return True
    try:
        return auth.get_validator() is not None
    except auth.AuthConfigurationError:
        return True


async def ask(build: Any, offer: Offer, caller: Caller, arguments: Any) -> types.ServerResult:
    """Run ``offer``'s specialist of ``build`` as ``caller`` on ``arguments``.

    ``offer`` was taken from ``build`` for this very request, so an agent a
    reload removed is already an unknown tool; a specialist missing from the
    build answers the same fixed text.
    """
    from agents.joule_mcp import UNKNOWN_TOOL  # deferred: a cycle otherwise

    checked = _check_arguments(arguments)
    if isinstance(checked, str):
        return _error(checked)
    question, conversation_id = checked
    if not caller.principal or (not caller.jwt and _needs_jwt()):
        return _error(USER_REQUIRED)
    specialist = (getattr(build, "specialists", None) or {}).get(offer.name)
    if specialist is None:
        return _error(UNKNOWN_TOOL)
    conversation_id = conversation_id or uuid.uuid4().hex
    key = f"{offer.slug}/{conversation_id}"

    # Bound here, in the handler's own task, and reset in it (see the module
    # docstring): the run below and every task it starts copy them.
    tokens = (
        (auth.current_jwt, auth.current_jwt.set(caller.jwt)),
        (auth.current_principal, auth.current_principal.set(caller.principal)),
        (auth.current_claims, auth.current_claims.set(caller.claims)),
        (access.current_access, access.current_access.set(caller.tier)),
    )
    counter = getattr(build, "in_flight", None)
    if counter is not None:
        counter.value += 1
    try:
        history = await store.get_history(caller.principal, key)
        try:
            with nexus_run(f"joule-{uuid.uuid4().hex}"), calling_agent(offer.name):
                result = await specialist.run(
                    question, message_history=history or None,
                    usage_limits=run_usage_limits(),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the class only leaves
            logger.warning("Joule Work MCP: the run of agent %r failed (%s)",
                           offer.name, type(exc).__name__)
            return _error(run_failed(type(exc).__name__))
        output = result.output
        answer = output if isinstance(output, str) else str(output)
        payload = {"answer": answer, "conversation_id": conversation_id}
        if result_chars(payload) > MAX_RESULT_CHARS:
            # Not stored either: the caller never saw this turn.
            logger.warning("Joule Work MCP: the answer of agent %r was over the cap",
                           offer.name)
            return _error(RESULT_TOO_LARGE)
        try:
            new_history = list(result.all_messages())
        except Exception:  # noqa: BLE001
            new_history = history
        await store.set_history(caller.principal, key, new_history)
        return types.ServerResult(types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload))],
            structuredContent=payload,
        ))
    finally:
        if counter is not None:
            counter.value -= 1
        for var, token in reversed(tokens):
            var.reset(token)
