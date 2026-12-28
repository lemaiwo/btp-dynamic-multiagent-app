"""Real-backend e2e server of saved dashboards: the real app with a scripted
model and two admin agents.

TEST-ONLY. Nothing under ``agents/`` or ``app.py`` imports this module, and
the MTA build leaves ``tests/`` out of the archive
(``tests/test_dashboards_stream_server.py`` checks both).

Why it exists: the Dashboards pages of the web chat were built against
``tests/e2e/webchat_fake_server.py`` (a hand-written mirror of the API). This
server runs the *real* backend -- the chat turn that makes a dashboard, Save
as dashboard (``POST /chat/api/my/dashboards/from-file``), the refresh run
with its deadline, retries and ledger, the edit, the owner rules -- so a
browser drives what the product really does. Only the outside world is
replaced:

- **the model**: one pydantic-ai ``FunctionModel`` (with a stream function)
  for every model name, behind the app's own logging wrapper so the usage
  ledger is written as in production. :class:`Script` is its script:

  * a chat turn whose text holds "dashboard" calls ``create_dashboard`` with
    :func:`chat_spec` (a table, a bar chart in percent points, a KPI); "wide
    dashboard" sends :func:`wide_spec` (twelve tables of twenty columns: the
    save refuses it with "too many columns");
  * a refresh (the run offers the output tool ``submit_data``) hands in
    :func:`refresh_data` with new values on every run; a refresh request that
    starts with ``bad`` hands in :data:`BAD_DATA` on every try (the run ends
    ``invalid_data``), ``slow`` sleeps :data:`SLOW_SECONDS` first (past the
    deadline patched to :data:`DEADLINE_SECONDS`: ``timeout``), ``text``
    answers with text only (``no_result``);
- **the agents**: ``reporter`` (one read-only built-in, ``builtin:sapnotes``,
  which the script never calls: every agent row holds at least one server,
  and a remote MCP server would be connected at the start of a run) and
  ``writer`` (a ``builtin:jira`` entry with ``allow_comment: true``, which the
  refresh rule refuses: Save does not offer it);
- **the signed-in user**: no XSUAA binding, but the validator of the
  connectors e2e server in its place, so the tier rules run as on Cloud
  Foundry. Every request without an ``Authorization`` header gets an unsigned
  token (:class:`E2EApp`): the developer ``local-dev`` by default, the basic
  user ``basic-user@example.org`` while the browser holds the cookie
  ``e2e_user=basic`` (``GET /_e2e/as/basic``; ``/_e2e/as/dev`` goes back).

Test-only routes under ``/_e2e`` (outside the app's middleware; no token in
any answer):

- ``GET /_e2e/dashboards``: every dashboard row (all users), with its layout;
- ``GET /_e2e/dashboards/{id}/snapshots``: the snapshots, newest first, with
  their data and model;
- ``GET /_e2e/ledger`` (``?dashboard=<id>``): the ledger rows of source
  ``dashboard``;
- ``GET /_e2e/model/calls`` (``?reset=1`` empties it): what the scripted model
  was asked (kind ``chat`` or ``refresh`` and the answer it gave);
- ``POST /_e2e/dashboards/{id}/age`` (``?minutes=N``, default 120): moves the
  snapshots' ``created_at`` and ``last_refreshed_at`` back by N minutes, so an
  ``on_open`` dashboard reads stale;
- ``POST /_e2e/dashboards/{id}/later-version``: writes layout version 99 into
  the row, which this version cannot show (422 on open);
- ``GET /_e2e/as/{dev|basic}``: sets the user cookie and goes to ``/chat``.

Start (from the repo root)::

    .venv/Scripts/python tests/e2e/dashboards_stream_server.py
    # -> http://127.0.0.1:7936/chat#/dashboards

Every start deletes and recreates the SQLite file (``E2E_DASHBOARDS_DB``,
default ``<temp dir>/btp-agent-e2e-dashboards.db``); a clean shutdown deletes
it again. The process ignores the developer's ``.env`` and any
``DATABASE_URL`` in the environment.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, MutableMapping

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = 7936
BASE = f"http://{HOST}:{PORT}"
DB_FILE = Path(os.environ.get("E2E_DASHBOARDS_DB")
               or Path(tempfile.gettempdir()) / "btp-agent-e2e-dashboards.db")
NO_SEED = ROOT / "tests" / "e2e" / "_no_dashboards_seed.json"  # never exists: empty registry
E2E_PREFIX = "/_e2e"
MODEL_NAME = "scripted"
DEADLINE_SECONDS = 5  # in place of dashboard_refresh.REFRESH_SECONDS (300)
SLOW_SECONDS = 30  # a "slow" refresh sleeps this long: past the deadline

# What the app reads per request (not only at import), so the test sets them
# in its fixture as well (another test module may have set them at import).
RUNTIME_ENV = {"PUBLIC_BASE_URL": BASE}
RUNTIME_UNSET = ("VCAP_SERVICES", "VCAP_APPLICATION", "AUTH_REQUIRED", "OIDC_ISSUER",
                 "CHAT_DASHBOARDS", "CHAT_MEMORY", "AUTH_TOKEN_HEADER")


def configure_env(environ: MutableMapping[str, str] = os.environ) -> None:
    """Point the app at the throw-away SQLite file and unreachable
    placeholders. Overrides rather than defaults: a developer's shell
    ``DATABASE_URL`` must never receive e2e writes."""
    environ.update(RUNTIME_ENV)
    environ.update({
        "DATABASE_URL": f"sqlite+aiosqlite:///{DB_FILE.as_posix()}",
        # The registry build constructs an AI Core client; nothing calls it.
        "AICORE_CLIENT_ID": "e2e",
        "AICORE_CLIENT_SECRET": "e2e",
        "AICORE_AUTH_URL": "http://127.0.0.1:9",
        "AICORE_BASE_URL": "http://127.0.0.1:9/v2",
        "AICORE_RESOURCE_GROUP": "default",
        "IDE_SEED": "false",
        "DATA_CATALOG_EMBEDDINGS": "0",
    })
    for name in RUNTIME_UNSET:
        environ.pop(name, None)


if __name__ == "__main__":
    # Before anything imports ``agents.db``, which reads DATABASE_URL at import.
    sys.path.insert(0, str(ROOT))
    configure_env()
    import dotenv

    # app.py calls load_dotenv(); a developer's .env must not add an XSUAA
    # binding or anything else to this process.
    dotenv.load_dotenv = lambda *args, **kwargs: False

import asyncio  # noqa: E402
import copy  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

from connectors_stream_server import (  # noqa: E402  (the validator and the users)
    USERS,
    E2EValidator,
    _cookie,
    token_for,
)
from pydantic_ai.messages import (  # noqa: E402
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse, RedirectResponse, Response  # noqa: E402
from starlette.routing import Route  # noqa: E402

from agents import auth  # noqa: E402
from agents.db import (  # noqa: E402
    AgentConfig,
    ChatConversation,
    ChatFile,
    ChatMessage,
    ModelUsage,
    SessionLocal,
)
from agents.nexus.logged_model import wrap  # noqa: E402
from agents.webchat import dashboard_refresh  # noqa: E402
from agents.webchat.dashboard_models import ChatDashboard, ChatDashboardSnapshot  # noqa: E402

# ---------------------------------------------------------------------------
# The data: what the chat makes, what a refresh hands in
# ---------------------------------------------------------------------------
TEAMS = ("Platform", "Data", "Mobile")
# Fails the contract of the chat dashboard (w0 is a list; w1 and w2 required).
BAD_DATA: dict[str, Any] = {"w0": "not a list"}


def chat_spec() -> dict[str, Any]:
    """The chat dashboard: a table, a bar chart in percent points, a KPI."""
    return {
        "title": "Open items",
        "description": "Open and closed items per team.",
        "widgets": [
            {"type": "table", "title": "Items per team",
             "data": {"columns": ["Team", "Open", "Closed"],
                      "rows": [["Platform", 12, 30], ["Data", 7, 18], ["Mobile", 4, 9]]}},
            {"type": "bar", "title": "Done per team", "format": "percent",
             "data": {"columns": ["Team", "Done"],
                      "rows": [["Platform", 45], ["Data", 62], ["Mobile", 80]]},
             "x": "Team", "y": ["Done"]},
            {"type": "kpi", "title": "Open items", "value": 23, "delta": -3,
             "delta_label": "vs last week", "better": "lower", "trend": [30, 28, 26, 23]},
        ],
    }


def wide_spec() -> dict[str, Any]:
    """Twelve tables of twenty columns: more than 200 contract properties."""
    block = {"columns": [f"col{k}" for k in range(20)], "rows": [list(range(20))]}
    return {"title": "Wide", "widgets": [
        {"type": "table", "title": f"Table {i + 1}", "data": copy.deepcopy(block)}
        for i in range(12)]}


def refresh_data(n: int) -> dict[str, Any]:
    """The data of the n-th good refresh (1, 2, ...): new values each time,
    in the contract of :func:`chat_spec`; percent as points (0..100)."""
    opened = [12 + 3 * n, 7 + 2 * n, 4 + n]
    closed = [30 + n, 18 + 2 * n, 9 + 3 * n]
    done = [min(100, 45 + 5 * n), min(100, 62 + 4 * n), min(100, 80 + 2 * n)]
    total = sum(opened)
    return {
        "w0": [{"c0": t, "c1": o, "c2": c} for t, o, c in zip(TEAMS, opened, closed)],
        "w1": [{"c0": t, "c1": d} for t, d in zip(TEAMS, done)],
        "w2": {"value": total, "delta": 6, "trend": [total - 6 * k for k in range(4, -1, -1)]},
    }


# ---------------------------------------------------------------------------
# The scripted model
# ---------------------------------------------------------------------------
_REQUEST = re.compile(r"<refresh-request>\s*(.*?)\s*</refresh-request>", re.DOTALL)
SUBMIT = "submit_data"


def _text(part: UserPromptPart) -> str:
    content = part.content
    if isinstance(content, str):
        return content
    return "\n".join(x for x in content if isinstance(x, str))


def _turn(messages: list[Any]) -> tuple[str, list[tuple[str, Any]]]:
    """The latest user prompt and the tool outcomes after it."""
    prompt, outcomes = "", []
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                prompt, outcomes = _text(part), []
            elif isinstance(part, ToolReturnPart):
                outcomes.append((part.tool_name, part.content))
            elif isinstance(part, RetryPromptPart):
                outcomes.append(("retry:" + str(part.tool_name), part.content))
    return prompt, outcomes


def _is_refresh(info: AgentInfo) -> bool:
    return any(t.name == SUBMIT for t in info.output_tools)


def _request(prompt: str) -> str:
    found = _REQUEST.search(prompt)
    return found.group(1).strip().lower() if found else ""


class Script:
    """The model's script (see the module docstring); ``calls`` records each
    request as ``{"kind": "chat"|"refresh", "answer": ...}`` (no prompt)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self._good = 0

    def reset(self) -> None:
        self.calls.clear()
        self._good = 0

    def slow(self, messages: list[Any], info: AgentInfo) -> bool:
        return _is_refresh(info) and _request(_turn(messages)[0]).startswith("slow")

    def decide(self, messages: list[Any], info: AgentInfo) -> tuple[str, Any, Any]:
        """``("call", tool, args)`` or ``("text", answer, None)``."""
        prompt, outcomes = _turn(messages)
        if _is_refresh(info):
            request = _request(prompt)
            if request.startswith("bad"):
                self.calls.append({"kind": "refresh", "answer": "bad"})
                return ("call", SUBMIT, {"data": copy.deepcopy(BAD_DATA)})
            if request.startswith("text"):
                self.calls.append({"kind": "refresh", "answer": "text"})
                return ("text", "The open items look the same as last time.", None)
            self._good += 1
            self.calls.append({"kind": "refresh", "answer": "data"})
            return ("call", SUBMIT, {"data": refresh_data(self._good)})
        low = prompt.lower()
        made = [result for name, result in outcomes if name.endswith("create_dashboard")]
        if made:
            self.calls.append({"kind": "chat", "answer": "text"})
            result = made[-1]
            if isinstance(result, dict) and "error" in result:
                return ("text", "The dashboard could not be made.", None)
            return ("text", "Here is the dashboard of the open items per team.", None)
        tool = next((t.name for t in info.function_tools
                     if t.name.endswith("create_dashboard")), None)
        if "dashboard" in low and tool:
            spec = wide_spec() if "wide" in low else chat_spec()
            self.calls.append({"kind": "chat", "answer": "create_dashboard"})
            return ("call", tool, {"filename": "open-items", **spec})
        self.calls.append({"kind": "chat", "answer": "text"})
        return ("text", "Hello from the scripted model. Ask me for a dashboard.", None)

    async def respond(self, messages: list[Any], info: AgentInfo) -> ModelResponse:
        if self.slow(messages, info):
            await asyncio.sleep(SLOW_SECONDS)
        kind, a, b = self.decide(messages, info)
        if kind == "call":
            return ModelResponse(parts=[ToolCallPart(tool_name=a, args=b)])
        return ModelResponse(parts=[TextPart(a)])

    async def stream(self, messages: list[Any], info: AgentInfo):
        if self.slow(messages, info):
            await asyncio.sleep(SLOW_SECONDS)
        kind, a, b = self.decide(messages, info)
        if kind == "call":
            yield {0: DeltaToolCall(name=a, json_args=json.dumps(b))}
        else:
            yield a


SCRIPT = Script()
# Behind the app's logging wrapper, as ``agents.shared.get_model`` returns
# every model: it feeds the usage ledger (the register itself is off).
MODEL = wrap(FunctionModel(SCRIPT.respond, stream_function=SCRIPT.stream,
                           model_name=MODEL_NAME), MODEL_NAME)


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------
def install(patch: Callable[[Any, str, Any], None] = setattr) -> None:
    """Patch the app's seams: the validator, the model and the refresh
    deadline. ``patch`` is ``setattr`` in the server, ``monkeypatch.setattr``
    in tests."""
    import agents.registry as registry_mod
    import agents.shared as shared
    import agents.webchat.run as run_mod

    patch(auth, "_validator", E2EValidator())
    patch(auth, "_validator_checked", True)
    for module in (shared, registry_mod, run_mod):
        if hasattr(module, "get_model"):
            patch(module, "get_model", lambda name=None: MODEL)
        if hasattr(module, "default_model_name"):
            patch(module, "default_model_name", lambda: MODEL_NAME)
    patch(run_mod, "available_models", lambda: [MODEL_NAME])
    patch(dashboard_refresh, "REFRESH_SECONDS", DEADLINE_SECONDS)


def agent_rows() -> list[AgentConfig]:
    """``reporter`` (may refresh) and ``writer`` (its Jira entry may comment:
    the refresh rule refuses it)."""
    common = {"enabled": 1, "expose_chat": 1, "tier": "basic", "peers_json": "[]"}
    return [
        AgentConfig(name="reporter", description="Reports on the open items of the teams.",
                    instructions="Answer with the figures you are asked for.",
                    mcp_url="builtin:sapnotes", auth_mode="none", **common),
        AgentConfig(name="writer", description="Comments on Jira issues.",
                    instructions="Comment on the issues you are asked about.",
                    mcp_url="builtin:jira", auth_mode="destination",
                    oauth_json=json.dumps({"destination": "JIRA_EXAMPLE", "project": "ABC",
                                           "allow_comment": True}), **common),
    ]


async def add_agents() -> None:
    async with SessionLocal() as db:
        db.add_all(agent_rows())
        await db.commit()


WIPED = (ChatDashboardSnapshot, ChatDashboard, ModelUsage, ChatMessage, ChatFile,
         ChatConversation, AgentConfig)


async def wipe() -> None:
    """Empty the tables a run writes (tests)."""
    async with SessionLocal() as db:
        for model in WIPED:
            await db.execute(delete(model))
        await db.commit()


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return value


def _json(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def control_app() -> Starlette:
    """The ``/_e2e`` routes (see the module docstring)."""

    async def dashboards(request: Request) -> Response:
        async with SessionLocal() as db:
            rows = (await db.execute(select(ChatDashboard)
                                     .order_by(ChatDashboard.created_at))).scalars().all()
        return JSONResponse({"dashboards": [
            {"id": r.id, "principal": r.principal, "title": r.title,
             "description": r.description, "agent_ref": r.agent_ref, "access": r.access,
             "refresh_prompt": r.refresh_prompt, "refresh_mode": r.refresh_mode,
             "stale_after_minutes": r.stale_after_minutes, "revision": r.revision,
             "refresh_status": r.refresh_status,
             "refresh_started_at": _iso(r.refresh_started_at),
             "last_refreshed_at": _iso(r.last_refreshed_at),
             "last_refresh_status": r.last_refresh_status,
             "last_refresh_error": r.last_refresh_error,
             "source_conversation_id": r.source_conversation_id,
             "created_at": _iso(r.created_at), "updated_at": _iso(r.updated_at),
             "layout": _json(r.layout_json)} for r in rows]})

    async def snapshots(request: Request) -> Response:
        async with SessionLocal() as db:
            rows = (await db.execute(
                select(ChatDashboardSnapshot)
                .where(ChatDashboardSnapshot.dashboard_id == request.path_params["id"])
                .order_by(ChatDashboardSnapshot.created_at.desc(),
                          ChatDashboardSnapshot.id.desc()))).scalars().all()
        return JSONResponse({"snapshots": [
            {"id": r.id, "created_at": _iso(r.created_at), "model": r.model,
             "data": _json(r.data_json)} for r in rows]})

    async def ledger(request: Request) -> Response:
        query = select(ModelUsage).where(ModelUsage.source == "dashboard")
        if request.query_params.get("dashboard"):
            query = query.where(ModelUsage.parent_id == request.query_params["dashboard"])
        async with SessionLocal() as db:
            rows = (await db.execute(query.order_by(ModelUsage.created_at))).scalars().all()
        return JSONResponse({"rows": [
            {"source": r.source, "ref_id": r.ref_id, "parent_id": r.parent_id,
             "model": r.model, "input_tokens": r.input_tokens,
             "output_tokens": r.output_tokens, "cache_read_tokens": r.cache_read_tokens,
             "requests": r.requests, "created_at": _iso(r.created_at)} for r in rows]})

    async def model_calls(request: Request) -> Response:
        answer = {"calls": list(SCRIPT.calls)}
        if request.query_params.get("reset") == "1":
            SCRIPT.calls.clear()
        return JSONResponse(answer)

    async def age(request: Request) -> Response:
        try:
            minutes = int(request.query_params.get("minutes", "120"))
        except ValueError:
            return JSONResponse({"error": "minutes must be a whole number"}, status_code=400)
        back = timedelta(minutes=minutes)
        did = request.path_params["id"]
        async with SessionLocal() as db:
            row = (await db.execute(select(ChatDashboard)
                                    .where(ChatDashboard.id == did))).scalar_one_or_none()
            if row is None:
                return JSONResponse({"aged": 0})
            if row.last_refreshed_at is not None:
                row.last_refreshed_at = row.last_refreshed_at - back
            snaps = (await db.execute(select(ChatDashboardSnapshot).where(
                ChatDashboardSnapshot.dashboard_id == did))).scalars().all()
            for snap in snaps:
                snap.created_at = snap.created_at - back
            await db.commit()
        return JSONResponse({"aged": 1})

    async def later_version(request: Request) -> Response:
        async with SessionLocal() as db:
            row = (await db.execute(select(ChatDashboard).where(
                ChatDashboard.id == request.path_params["id"]))).scalar_one_or_none()
            if row is None:
                return JSONResponse({"written": 0})
            layout = json.loads(row.layout_json)
            layout["version"] = 99
            row.layout_json = json.dumps(layout, separators=(",", ":"))
            await db.commit()
        return JSONResponse({"written": 1})

    async def as_user(request: Request) -> Response:
        who = request.path_params["who"]
        if who not in USERS:
            return JSONResponse({"error": "dev or basic"}, status_code=404)
        answer = RedirectResponse("/chat", status_code=302)
        answer.set_cookie("e2e_user", who, path="/", samesite="lax")
        return answer

    one = f"{E2E_PREFIX}/dashboards/{{id}}"
    return Starlette(routes=[
        Route(f"{E2E_PREFIX}/dashboards", dashboards, methods=["GET"]),
        Route(f"{one}/snapshots", snapshots, methods=["GET"]),
        Route(f"{one}/age", age, methods=["POST"]),
        Route(f"{one}/later-version", later_version, methods=["POST"]),
        Route(f"{E2E_PREFIX}/ledger", ledger, methods=["GET"]),
        Route(f"{E2E_PREFIX}/model/calls", model_calls, methods=["GET"]),
        Route(f"{E2E_PREFIX}/as/{{who}}", as_user, methods=["GET"]),
    ])


class E2EApp:
    """``/_e2e/...`` to :func:`control_app`; every other HTTP request gets the
    token of the cookie's user (developer by default) when it carries no
    ``Authorization``, standing in for the approuter's forwarded JWT."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.control = control_app()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(E2E_PREFIX + "/"):
            await self.control(scope, receive, send)
            return
        if scope["type"] == "http":
            headers = list(scope.get("headers") or ())
            if not any(k.lower() == b"authorization" for k, _ in headers):
                who = "basic" if _cookie(headers, "e2e_user") == "basic" else "dev"
                scope = dict(scope)
                scope["headers"] = [*headers,
                                    (b"authorization", f"Bearer {token_for(who)}".encode())]
        await self.app(scope, receive, send)


def _remove_db() -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{DB_FILE}{suffix}").unlink(missing_ok=True)


def main() -> None:
    from contextlib import asynccontextmanager

    import uvicorn

    import app as app_mod  # after configure_env: agents.db reads DATABASE_URL
    from agents.registry import registry

    _remove_db()
    install()
    app_mod.SEED_FILE = NO_SEED
    app = app_mod.app
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(asgi_app):
        async with original(asgi_app) as state:
            await add_agents()
            await registry.reload()
            yield state
        from agents.db import engine

        await engine.dispose()
        _remove_db()

    app.router.lifespan_context = lifespan
    print(f"pid {os.getpid()}: dashboards e2e backend on http://{HOST}:{PORT}/chat "
          f"(db {DB_FILE})", flush=True)
    try:
        uvicorn.run(E2EApp(app), host=HOST, port=PORT, log_level="info")
    finally:
        _remove_db()


if __name__ == "__main__":
    main()
