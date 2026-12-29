"""SAP BTP Management — Dynamic Multi-Agent Application.

Combines:
- A FastAPI admin UI (XSUAA-secured) for CRUD on agent configurations,
  import/export, and registry reload.
- A pydantic-ai chat web UI, served from a dynamic wrapper that is
  refreshed whenever the agent registry is reloaded.
- JWT-forwarding middleware that binds the incoming user token to a
  contextvar, so MCP servers receive the user's identity on each call.

Start with:
    python app.py
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import ModuleType

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO)
# httpx logs "HTTP Request: <METHOD> <url>" at INFO for every request, with the
# URL as it is sent: back-end host, key values in the path and query values
# (an OData $filter, a search term) of every user. None of that belongs in the
# platform log, so both libraries only log warnings and errors.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger("app")

# Import after load_dotenv so SAP AI Core & XSUAA env vars are available.
from fastapi import FastAPI  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from sqlalchemy import literal_column, select  # noqa: E402

from agents import (  # noqa: E402
    joule_mcp,
    joule_oauth,
    model_usage_store,  # noqa: E402
    workflow_approvals,
)
from agents.a2a import router as a2a_router  # noqa: E402
from agents.admin import router as admin_router  # noqa: E402
from agents.admin import seed_from_file_if_empty  # noqa: E402
from agents.api_runs import router as runs_router  # noqa: E402
from agents.auth import (  # noqa: E402
    InvalidToken,
    auth_enforced,
    authenticate,
    current_base_url,
    current_claims,
    current_jwt,
    current_principal,
    get_validator,
    public_base_url,
    token_header,
)
from agents.chat_app import dynamic_chat_app  # noqa: E402
from agents.connectors import confirm_outcomes as connector_outcomes  # noqa: E402
from agents.connectors import confirmations as connector_confirmations  # noqa: E402
from agents.connectors.confirm_routes import router as connector_confirm_router  # noqa: E402
from agents.data_catalog import embedding_run  # noqa: E402
from agents.data_catalog.embedding_routes import (  # noqa: E402
    drain_deploys as drain_embedding_deploys,
)
from agents.db import (  # noqa: E402
    SessionLocal,
    init_db,
    purge_odata_audit,
    sweep_stale_runs,
    sweep_stale_workflow_runs,
)
from agents.ide import approvals as ide_approvals  # noqa: E402
from agents.ide import runner as ide_runner  # noqa: E402
from agents.ide.review_routes import router as ide_review_router  # noqa: E402
from agents.ide.routes import install_validation_handler  # noqa: E402
from agents.ide.routes import router as ide_router  # noqa: E402
from agents.ide.seed import ensure_ide_seed  # noqa: E402
from agents.ide.store import (  # noqa: E402
    APPROVAL_TTL_MIN,
    IDE_AUDIT_RETENTION_DAYS,
    IDE_DIAGNOSE_RETENTION_DAYS,
    IDE_SESSION_RETENTION_DAYS,
    expire_pending_approvals,
    purge_audit_older_than,
    purge_sessions_older_than,
    reset_running_ide_sessions,
)
from agents.inbox_routes import page_router as inbox_page_router  # noqa: E402
from agents.inbox_routes import router as inbox_router  # noqa: E402
from agents.invoke import cancel_all_invoke_runs  # noqa: E402
from agents.invoke import router as invoke_router  # noqa: E402
from agents.job_runner import cancel_all_runs  # noqa: E402
from agents.oauth2 import refresh_scheduled_tokens  # noqa: E402
from agents.oauth_routes import router as oauth_router  # noqa: E402
from agents.odata import audit as odata_audit  # noqa: E402
from agents.odata.audit import ODATA_AUDIT_RETENTION_DAYS  # noqa: E402
from agents.reconcile import run as reconcile_run  # noqa: E402
from agents.reconcile import runs_store as reconcile_runs_store  # noqa: E402
from agents.registry import registry  # noqa: E402
from agents.webchat import (  # noqa: E402
    channel_runner,
    dashboard_refresh,
    dashboard_store,
    routine_runner,
)
from agents.webchat import run as webchat_run  # noqa: E402
from agents.webchat import store as webchat_store  # noqa: E402
from agents.webchat.channel_routes import router as webchat_channel_router  # noqa: E402
from agents.webchat.my_routes import router as webchat_my_router  # noqa: E402
from agents.webchat.routes import page_router as webchat_page_router  # noqa: E402
from agents.webchat.routes import router as webchat_router  # noqa: E402
from agents.workflow_runner import cancel_all_workflow_runs  # noqa: E402

SEED_FILE = Path(__file__).resolve().parent / "agents.seed.json"
IDE_SEED_FILE = Path(__file__).resolve().parent / "agents" / "ide" / "seed.ide.json"


# ---------------------------------------------------------------------------
# Lifespan: init DB, seed if empty, build initial registry
# ---------------------------------------------------------------------------
DB_HEARTBEAT_SECONDS = float(os.environ.get("DB_HEARTBEAT_SECONDS", "60"))


# ``SELECT 1`` as each database writes it: Postgres and SQLite take it as it
# stands, SAP HANA has no SELECT without FROM and gets ``SELECT 1 FROM DUMMY``
# from its dialect. A ``text()`` statement would be sent unchanged.
HEARTBEAT = select(literal_column("1"))


async def _db_heartbeat(interval: float) -> None:
    """Touch the database on a timer so no user pays for the pool going cold.

    `/healthz` answers from memory and the admin UI is idle most of the day,
    so without this the pool sits untouched for hours. Measured on ACC, the
    first DB-backed request after such a gap cost 8s (10 minutes idle) to 18s
    (overnight) while a concurrent request that opened no session answered in
    20ms. A `SELECT 1` a minute keeps a connection established, so that cost
    lands here instead of on whoever opens the admin UI next.

    QueuePool hands out connections FIFO, so successive beats rotate through
    the pool rather than refreshing one connection and letting the rest die.

    Never raises: a failed beat is logged and the next one retries. The pool
    is self-healing via `pool_pre_ping` regardless, so a heartbeat that cannot
    reach the database is a warning, not a reason to take the app down.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            async with SessionLocal() as session:
                await session.execute(HEARTBEAT)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("Database heartbeat failed", exc_info=True)


TOKEN_KEEPWARM_SECONDS = float(os.environ.get("TOKEN_KEEPWARM_SECONDS", "21600"))


async def _token_keepwarm(interval: float) -> None:
    """Refresh the tokens scheduled runs need, before a run needs them.

    OAuth refresh is otherwise lazy: it happens only when an outbound MCP call
    finds an expired access token. Between nightly runs nothing calls anything,
    so the stored token simply ages -- and the first thing to notice is the
    03:12 run failing with nobody watching.

    Six hours by default: comfortably inside any sane access-token lifetime,
    and frequent enough that a refresh-rotating authorization server keeps
    re-issuing the refresh token. Set TOKEN_KEEPWARM_SECONDS=0 to disable.

    This cannot rescue a refresh token with a fixed absolute lifetime -- see
    refresh_scheduled_tokens. GET /admin/api/credential-health is what surfaces
    that case, and the admin UI raises it to the operator.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            counts = await refresh_scheduled_tokens()
            if counts["failed"]:
                logger.warning("Token keep-warm: %s", counts)
            elif counts["checked"]:
                logger.info("Token keep-warm: %s", counts)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("Token keep-warm pass failed", exc_info=True)


async def _purge_ide_sessions() -> int:
    """One retention pass; returns the number of sessions deleted.

    Change sessions age from their last activity, diagnose sessions from
    creation (a hard data limit), the audit log has its own clock, stale
    pending approvals are expired and approvals left without an outcome are
    closed. Each pass has its own 0-disables switch,
    its own DB session and its own error handling, so one failing pass cannot
    skip the others.
    """
    purged = 0

    async def _pass(label: str, enabled: bool, fn) -> int:
        if not enabled:
            return 0
        try:
            async with SessionLocal() as session:
                n = await fn(session)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("IDE retention pass '%s' failed", label, exc_info=True)
            return 0
        if n:
            logger.info("IDE retention: %s: %d", label, n)
        return n

    purged += await _pass(
        "change sessions purged",
        IDE_SESSION_RETENTION_DAYS >= 1,
        lambda s: purge_sessions_older_than(s, IDE_SESSION_RETENTION_DAYS),
    )
    purged += await _pass(
        "diagnose sessions purged",
        IDE_DIAGNOSE_RETENTION_DAYS >= 1,
        lambda s: purge_sessions_older_than(
            s, IDE_DIAGNOSE_RETENTION_DAYS, session_type="diagnose", by="created_at"
        ),
    )
    await _pass(
        "audit rows purged",
        IDE_AUDIT_RETENTION_DAYS >= 1,
        lambda s: purge_audit_older_than(s, IDE_AUDIT_RETENTION_DAYS),
    )
    await _pass(
        "approvals expired",
        APPROVAL_TTL_MIN >= 1,
        lambda s: expire_pending_approvals(s, older_than_min=APPROVAL_TTL_MIN),
    )
    # Approved, but the ARC-1 call never reported back (a crash or redeploy
    # mid-call): closed as failed/interrupted with a trace_failed audit row.
    # Always on -- it only touches rows older than the arm timeout.
    await _pass(
        "interrupted approvals closed",
        True,
        ide_approvals.sweep_interrupted,
    )
    # The OData write audit log has its own clock (0 = keep forever). Not
    # counted in the return value, which is the number of IDE sessions.
    # `purge_odata_audit` commits the session this pass opens for it.
    await _pass(
        "odata audit rows purged",
        ODATA_AUDIT_RETENTION_DAYS >= 1,
        lambda s: purge_odata_audit(s, ODATA_AUDIT_RETENTION_DAYS),
    )
    # Web chat conversations (agents/webchat), aged from their last
    # activity; their messages and files go with them. 0 keeps them.
    await _pass(
        "chat conversations purged",
        webchat_store.CHAT_RETENTION_DAYS >= 1,
        lambda s: webchat_store.purge_older_than(s, webchat_store.CHAT_RETENTION_DAYS),
    )
    # Connector confirmation cards nobody decided in time: `expired` (their
    # record goes with the conversation, purged above). Always on.
    await _pass("connector confirmations expired", True, connector_outcomes.expire_due)
    # Dashboard snapshots age by the chat retention; the definitions stay.
    await _pass(
        "dashboard snapshots purged",
        webchat_store.CHAT_RETENTION_DAYS >= 1,
        lambda s: dashboard_store.purge_snapshots_older_than(
            s, webchat_store.CHAT_RETENTION_DAYS
        ),
    )
    # Workflow approval steps past their expiry are decided `expired` (the
    # same effect as a rejection). Always on. Not a `_pass`: expire_due opens
    # a session per approval it decides, and never raises.
    expired = await workflow_approvals.expire_due()
    if expired:
        logger.info("Retention: %d workflow approval(s) expired", expired)
    # The model usage ledger (cost in euros) outlives runs and conversations
    # on purpose (monthly sums); its own clock, 0 keeps it.
    await _pass(
        "model usage rows purged",
        model_usage_store.MODEL_USAGE_RETENTION_DAYS >= 1,
        lambda s: model_usage_store.purge_model_usage(
            s, model_usage_store.MODEL_USAGE_RETENTION_DAYS
        ),
    )
    return purged


async def _ide_purge_loop(interval: float) -> None:
    """Purge old IDE sessions every ``interval`` seconds (the startup pass is
    run by the lifespan itself)."""
    while True:
        await asyncio.sleep(interval)
        try:
            n = await _purge_ide_sessions()
            if n:
                logger.info("Purged %d old IDE session(s)", n)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("IDE session purge failed", exc_info=True)


def warn_on_unknown_pp_mode(environ: Mapping[str, str] | None = None) -> bool:
    """One WARNING at startup when ``CONNECTIVITY_PP_MODE`` is set to a value
    that is neither mode; whether it warned.

    A hint only. What enforces the setting is the refusal at request time
    (``agents.destination_auth.pp_mode_from_environment``): a signed-in
    user's on-premise OData call is refused rather than sent by a mechanism
    nobody chose. Without this line an operator finds the typo only when
    such a call fails. The value is not repeated.
    """
    from agents.destination import DestinationError
    from agents.destination_auth import PP_MODE_ENV, PP_MODES, pp_mode_from_environment

    try:
        pp_mode_from_environment(os.environ if environ is None else environ)
    except DestinationError:
        logger.warning(
            "%s is set to a value that is neither of %s: on-premise OData services "
            "that act as the signed-in user will refuse every call until it is "
            "corrected or removed",
            PP_MODE_ENV,
            " / ".join(PP_MODES),
        )
        return True
    return False


def serve_address(environ: Mapping[str, str] | None = None) -> tuple[str, int]:
    """``(host, port)`` for ``python app.py``, the local start path.

    Loopback unless ``HOST`` says otherwise: locally there is no XSUAA, so
    the admin routes are open to whoever can reach the port. Cloud Foundry
    does not come through here: ``mta.yaml`` starts uvicorn itself with
    ``--host 0.0.0.0``.
    """
    env = os.environ if environ is None else environ
    host = str(env.get("HOST") or "").strip() or "127.0.0.1"
    return host, int(env.get("PORT") or 7932)


def _nexus_lifecycle() -> ModuleType:
    """The agent register's lifecycle module, imported only when it is used.

    Never at module level: its import pulls in the register client and the
    destination code, and a failure there must stay inside the lifespan's
    guards instead of keeping the app from starting.
    """
    from agents.nexus import lifecycle

    return lifecycle


async def _stop_nexus(flush_seconds: float) -> None:
    """Shutdown of the agent register; a raise must not cut the shutdown gather short."""
    try:
        await _nexus_lifecycle().stop(flush_seconds=flush_seconds)
    except Exception as exc:
        logger.warning("agent register shutdown failed (%s)", type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail closed before anything is served: with AUTH_REQUIRED on (the
    # default on CF) and no XSUAA binding this raises AuthConfigurationError
    # and the process never comes up, instead of answering every route to
    # anyone. See the agents.auth module docstring.
    get_validator()
    await init_db()
    # A process that has just started owns no run, so every row still marked
    # `running` is a ghost from the previous process (crash, or a CF redeploy
    # mid-run) — sweep them all, not just the ones past their timeout.
    async with SessionLocal() as session:
        swept = await sweep_stale_runs(session, all_running=True)
        swept_wf = await sweep_stale_workflow_runs(session, all_running=True)
        # Only IDE rows past the ghost age: a fresh one may be another
        # instance's live run (its heartbeat keeps it fresh).
        ide_reset = await reset_running_ide_sessions(
            session, min_age_s=ide_runner.ghost_age()
        )
        # Web chat turns live in one process: any `running` one is a ghost.
        chat_reset = await webchat_store.reset_running(session)
        # Reconciliation runs are tasks of one process too (agents/reconcile/run.py).
        swept_rc = await reconcile_runs_store.sweep_running_at_startup(session)
        # A confirmed connector request whose send was in flight when the
        # previous process ended: whether it left is unknown (never resent).
        swept_cf = await connector_outcomes.sweep_at_startup(session)
        # Dashboard refreshes are tasks of one process: a `running` lock is a
        # ghost, recorded as `interrupted` (agents/webchat/dashboard_store.py).
        swept_dash = await dashboard_store.sweep_running_at_startup(session)
    if swept_dash:
        logger.info("Marked %d dashboard refresh(es) as interrupted", swept_dash)
    if swept_cf:
        logger.info("Marked %d connector confirmation(s) left sending as unknown", swept_cf)
    # Team channel mentions: a chain's token lived in the previous process's
    # memory only, so every open mention fails as `interrupted`.
    swept_mentions = await channel_runner.sweep_at_startup()
    if swept_mentions:
        logger.info("Marked %d open channel mention(s) as interrupted", swept_mentions)
    # Its periodic sweep: expired tokens, confirmations waited too long.
    channel_runner.start()
    if chat_reset:
        logger.info("Reset %d ghost web chat conversation(s) to idle", chat_reset)
    if ide_reset:
        logger.info("Reset %d ghost IDE session(s) to idle", ide_reset)
    if IDE_DIAGNOSE_RETENTION_DAYS < 1:
        # Allowed, but nobody should find out by accident: diagnose sessions
        # store raw dump and trace text of their (non-production) target.
        logger.warning(
            "IDE_DIAGNOSE_RETENTION_DAYS is %d: diagnose sessions are never "
            "purged, so the raw dump and trace text they store is kept until "
            "each session is deleted by hand",
            IDE_DIAGNOSE_RETENTION_DAYS,
        )
    if ODATA_AUDIT_RETENTION_DAYS < 1:
        # Allowed, but said out loud: the audit rows name entities by key
        # and users by principal, and nothing but this purge removes them.
        logger.warning(
            "ODATA_AUDIT_RETENTION_DAYS is %d: the OData write audit log is "
            "never purged; its rows (entity keys, principals) are kept forever",
            ODATA_AUDIT_RETENTION_DAYS,
        )
    warn_on_unknown_pp_mode()
    try:
        purged = await _purge_ide_sessions()
        if purged:
            logger.info("Purged %d old IDE session(s) at startup", purged)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        # Housekeeping must never keep the app from starting.
        logger.warning("IDE startup purge failed", exc_info=True)
    if swept:
        logger.info("Marked %d ghost job run(s) as interrupted", swept)
    if swept_wf:
        logger.info("Swept %d stale workflow run(s) at startup", swept_wf)
    if swept_rc:
        logger.info("Marked %d reconciliation run(s) as interrupted", swept_rc)
    # Approved workflow approvals whose continuation a restart cut off: the
    # run is `waiting`, which the workflow sweep above never touches.
    await workflow_approvals.sweep_resuming_at_startup()
    await seed_from_file_if_empty(SEED_FILE)
    await ensure_ide_seed(IDE_SEED_FILE)
    # The admin's direct model provider settings, before the first build.
    from agents import model_providers

    await model_providers.refresh()
    await registry.reload()
    dynamic_chat_app.refresh()
    # The agent register: never raises itself, but an unexpected error must
    # not keep the app from starting.
    try:
        await _nexus_lifecycle().start()
    except Exception as exc:
        logger.warning("agent register start-up failed (%s)", type(exc).__name__)
    # Web chat routines (agents/webchat/routine_runner.py): after the
    # registry is built; nothing starts with CHAT_ROUTINES=0. Never raises
    # for a database error (logged); anything else must not stop the start.
    # Awaited before the background tasks below are created, so its sweep
    # does not run beside them.
    try:
        await routine_runner.start()
    except Exception as exc:  # noqa: BLE001
        logger.warning("web chat routines did not start (%s)", type(exc).__name__)
    heartbeat: asyncio.Task | None = None
    if DB_HEARTBEAT_SECONDS > 0:
        heartbeat = asyncio.create_task(_db_heartbeat(DB_HEARTBEAT_SECONDS))
    keepwarm: asyncio.Task | None = None
    if TOKEN_KEEPWARM_SECONDS > 0:
        keepwarm = asyncio.create_task(_token_keepwarm(TOKEN_KEEPWARM_SECONDS))
    ide_purge = asyncio.create_task(_ide_purge_loop(86400))
    # The data catalogue graph follows the stored catalogue and agents
    # (agents/data_catalog). In the background: embedding calls may take
    # longer than a start is allowed to; rebuild_safely never raises.
    from agents.data_catalog.importer import rebuild_safely

    catalog_rebuild = asyncio.create_task(rebuild_safely(None, what="startup"))
    logger.info("Application startup complete")
    # The Joule Work MCP server (agents/joule_mcp.py): its session manager
    # runs for the lifespan; it ends first at shutdown, before the drains.
    async with joule_mcp.running():
        yield
    # Shutdown: cancel in-flight runs so each finalizes as `interrupted`
    # rather than being killed mid-await and leaving its row `running`.
    for task in (heartbeat, keepwarm, ide_purge, catalog_rebuild):
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    await cancel_all_runs()
    await cancel_all_invoke_runs()
    await cancel_all_workflow_runs()
    await workflow_approvals.cancel_all()
    await ide_runner.cancel_all()
    # Routines first: each cancels its own turn and records `canceled`.
    await routine_runner.stop()
    # Channel workers next: each cancels its turn and records the mention.
    await channel_runner.stop()
    # Dashboard refreshes before the chat turns: each records `canceled`
    # (bounded wait, never raises).
    await dashboard_refresh.cancel_all()
    await webchat_run.cancel_all_chat_runs()
    await embedding_run.cancel_all()
    await reconcile_run.cancel_all()

    # An approved trace whose ARC-1 call is in flight runs in its own task,
    # not in a run: let it record its outcome (armed / failed) rather than
    # leave the approval `approved` with nothing behind it. Each call is
    # bounded by ARM_TIMEOUT_S, so this wait is too.
    async def drain_ide_approvals() -> None:
        try:
            await asyncio.wait_for(
                ide_approvals.drain(), ide_approvals.ARM_TIMEOUT_S + 5
            )
        except TimeoutError:
            logger.warning(
                "IDE approval call(s) still running at shutdown; the next start "
                "closes them as interrupted"
            )

    # Side by side, not one after the other: Cloud Foundry kills the app 10 s
    # after SIGTERM. An AI Core deploy in flight is waited for, never
    # cancelled (drain_embedding_deploys, bounded, never raises).
    # A confirmed connector request (a mail, a meeting) being sent runs in
    # its own task: let it record its outcome. Bounded; one still running
    # stays `sending`, which the next start marks `unknown`.
    async def drain_connector_confirmations() -> None:
        left = await connector_confirmations.drain(8.0)
        if left:
            logger.warning("%d connector confirmation(s) still sending at shutdown", left)

    await asyncio.gather(
        drain_embedding_deploys(),
        drain_ide_approvals(),
        drain_connector_confirmations(),
        _stop_nexus(3.0),
    )
    # A write whose run was cancelled above still has its result to store
    # (its own shielded task). Bounded: `drain` gives up after its timeout
    # and never raises; a row left `intent` is explained in agents.odata.audit.
    left = await odata_audit.drain()
    if left:
        logger.warning(
            "%d OData audit result(s) not stored at shutdown; their rows stay 'intent'",
            left,
        )
    logger.info("Application shutdown complete")


# ---------------------------------------------------------------------------
# Middleware: bind JWT to contextvar for MCP forwarding.
#
# This is a pure-ASGI middleware (not Starlette's BaseHTTPMiddleware) because
# BaseHTTPMiddleware runs the endpoint in a separate task whose context is
# captured at call_next() time — for streaming responses (as pydantic-ai's
# chat uses) the middleware's `finally` can reset the contextvar before the
# body has finished streaming, making the bound JWT invisible to downstream
# MCP calls made during streaming.
# ---------------------------------------------------------------------------
ON_CF = "VCAP_APPLICATION" in os.environ

_STATE_CHANGING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_warned_no_public_url = False


def _origin_of(url: str) -> str:
    """``scheme://host[:port]`` of a URL, lowercased, for origin comparison."""
    parts = url.strip().lower().split("/")
    if len(parts) >= 3 and parts[1] == "":
        return f"{parts[0]}//{parts[2]}"
    return url.strip().lower()


class JWTBindingMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        extra_header = token_header().encode("latin-1")
        wanted = (
            b"authorization", b"x-forwarded-proto", b"x-forwarded-host", b"host",
            b"origin", b"sec-fetch-site",
        ) + ((extra_header,) if extra_header else ())
        hdrs: dict[bytes, bytes] = {}
        for key, value in scope.get("headers", []):
            lk = key.lower()
            if lk in wanted and lk not in hdrs:
                hdrs[lk] = value

        token: str | None = None
        auth_header = hdrs.get(b"authorization")
        if auth_header:
            parts = auth_header.decode("latin-1").split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                token = parts[1].strip()
        if extra_header:
            # The signing-in proxy's own header (AUTH_TOKEN_HEADER) wins: the
            # bare access token, validated below like any bearer token.
            forwarded = hdrs.get(extra_header, b"").decode("latin-1").strip()
            if forwarded:
                token = forwarded

        # On Cloud Foundry, any API request other than /healthz must come
        # through the approuter (which injects the user JWT). If there is no
        # token on a request that needs it, fail fast with a clear message
        # instead of letting the chat silently lose MCP authentication.
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        # /.well-known/agent-card.json is anonymously readable (Joule
        # and other A2A clients fetch it before authenticating). Admin,
        # A2A JSON-RPC and the chat UI still require a forwarded JWT.
        is_public = (
            path == "/healthz"
            or path.startswith("/.well-known/")
            or path.startswith("/static/")
            # The OAuth facade of the Joule Work MCP server: anonymous by
            # design (agents/joule_oauth.py); it never reads a bearer token.
            or joule_oauth.is_facade_path(path)
        )
        is_admin = path == "/admin" or path.startswith("/admin/")
        # The Joule Work MCP server answers a missing or bad token itself:
        # its 401 must carry the RFC 9728 challenge (agents/joule_mcp.py).
        is_joule_mcp = joule_mcp.is_mcp_path(path)
        # /admin is left to require_admin for the *missing* token case so its
        # own 401 is what the UI sees; a token that is present but invalid is
        # rejected here like everywhere else.
        # Behind an OIDC proxy (no XSUAA, OIDC_ISSUER set) the same holds.
        enforced = ON_CF or auth_enforced()
        needs_jwt = enforced and not is_public and not is_admin and not is_joule_mcp
        if needs_jwt and not token:
            logger.warning(
                "Rejecting %s %s: no JWT — did you hit the approuter URL?",
                method, path,
            )
            await _send_json(
                send,
                401,
                {
                    "detail": "Missing bearer token. This app must be accessed "
                    "through its approuter URL so the user JWT is forwarded."
                },
            )
            return

        # Forwarded scheme/host as the approuter reports them.
        fwd_origin: str | None = None
        host = hdrs.get(b"x-forwarded-host") or hdrs.get(b"host")
        if host:
            proto_h = hdrs.get(b"x-forwarded-proto")
            scheme = (
                proto_h.decode("latin-1").split(",")[0].strip()
                if proto_h
                else scope.get("scheme", "https")
            )
            host_str = host.decode("latin-1").split(",")[0].strip()
            fwd_origin = f"{scheme}://{host_str}"

        # Public base URL (scheme://host) used to build the OAuth2
        # redirect_uri (PUBLIC_BASE_URL / A2A_PUBLIC_URL — the same resolver
        # scheduled runs use). Locally it falls back to the forwarded headers.
        # On CF it does not: the value ends up as a registered redirect_uri
        # and, for DCR servers, re-registers the shared client whenever it
        # changes, so a client-controlled header must not feed it. mta.yaml
        # wires PUBLIC_BASE_URL from the approuter route, so on CF it is only
        # empty when a deployment overrides that with nothing.
        base_url = public_base_url() or ""
        if not base_url:
            if ON_CF:
                global _warned_no_public_url
                if not _warned_no_public_url:
                    _warned_no_public_url = True
                    logger.warning(
                        "PUBLIC_BASE_URL/A2A_PUBLIC_URL is not set; refusing to "
                        "derive the public URL from X-Forwarded-Host on Cloud "
                        "Foundry. Per-user OAuth2 sign-in will not work until "
                        "it is configured."
                    )
            elif fwd_origin:
                base_url = fwd_origin

        # CSRF guard for the admin API, the web chat API and the inbox API.
        # The approuter routes run with csrfProtection off, so a
        # state-changing request under /admin, /chat/api or /inbox/api that
        # the browser attributes to another site is refused here. Browsers
        # send Origin on every cross-site POST/PUT/PATCH/DELETE;
        # server-to-server callers (the job scheduler on /api/*/run) send
        # none and are not affected, and these three are the only prefixes
        # checked.
        is_chat_api = path == "/chat/api" or path.startswith("/chat/api/")
        is_inbox_api = path == "/inbox/api" or path.startswith("/inbox/api/")
        if (is_admin or is_chat_api or is_inbox_api) and method in _STATE_CHANGING:
            fetch_site = (hdrs.get(b"sec-fetch-site") or b"").decode("latin-1").strip().lower()
            origin_h = hdrs.get(b"origin")
            if fetch_site not in ("same-origin", "none") and origin_h:
                origin = _origin_of(origin_h.decode("latin-1"))
                allowed = {
                    _origin_of(u)
                    for u in (base_url, public_base_url() or "", fwd_origin or "") if u
                }
                if origin not in allowed:
                    logger.warning(
                        "Rejecting %s %s: Origin %r is not this app (%s)",
                        method, path, origin, ", ".join(sorted(allowed)) or "-",
                    )
                    await _send_json(
                        send, 403,
                        {"detail": "Cross-site request refused: Origin does not match this app."},
                    )
                    return

        # Validate the token once; the dependencies reuse the claims.
        try:
            claims, principal = await authenticate(token)
        except InvalidToken as e:
            if not is_public:
                logger.warning("Rejecting %s %s: %s", method, path, e)
                if is_joule_mcp:
                    await joule_mcp.send_unauthorized(send)
                    return
                await _send_json(send, 401, {"detail": f"Invalid bearer token: {e}"})
                return
            # Anonymous paths (agent card, static assets) serve without an
            # identity; a stale token there is dropped, not fatal.
            claims, principal = None, None
        if enforced and not is_public and token and principal is None:
            # Validated (or unverifiable in an open deployment) but carries no
            # usable identity: nothing downstream could key a user on it.
            logger.warning("Rejecting %s %s: token yields no principal", method, path)
            if is_joule_mcp:
                await joule_mcp.send_unauthorized(send)
                return
            await _send_json(send, 401, {"detail": "Bearer token carries no user identity."})
            return

        if token:
            logger.info("JWT bound for %s %s", method, path)

        marker = current_jwt.set(token)
        marker_principal = current_principal.set(principal)
        marker_claims = current_claims.set(claims)
        marker_base = current_base_url.set(base_url)
        try:
            await self.app(scope, receive, send)
        finally:
            current_jwt.reset(marker)
            current_principal.reset(marker_principal)
            current_claims.reset(marker_claims)
            current_base_url.reset(marker_base)


async def _send_json(send, status_code: int, body: dict) -> None:
    import json as _json
    payload = _json.dumps(body).encode()
    await send({
        "type": "http.response.start",
        "status": status_code,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": payload})


# ---------------------------------------------------------------------------
# FastAPI app assembly
# ---------------------------------------------------------------------------
app = FastAPI(title="SAP BTP Multi-Agent", lifespan=lifespan)
app.add_middleware(JWTBindingMiddleware)
app.include_router(admin_router)
# A2A (Agent-to-Agent) protocol — exposes the orchestrator to SAP Joule
# and other A2A-capable clients. Must be included before the catch-all
# chat mount so /.well-known/agent-card.json and /a2a resolve here.
app.include_router(a2a_router)
# OAuth2 per-user authorization callback (auth_mode="oauth2"). Registered
# before the chat mount so /oauth/callback resolves here.
app.include_router(oauth_router)
# Scheduler-facing run endpoint (POST /api/agents/{slug}/run). Registered
# before the chat mount so it resolves here rather than falling through to
# the catch-all.
app.include_router(runs_router)
# Invoke API (POST /api/invoke/{slug}, GET /api/invoke/runs/{id}), `invoke`
# scope; before the chat mount for the same reason.
app.include_router(invoke_router)
# Web chat (the page at GET /, GET /chat redirecting there, and
# /chat/api/...), any signed-in user; before the chat mount, which would
# otherwise answer every path, the root included.
app.include_router(webchat_page_router)
app.include_router(webchat_router)
app.include_router(webchat_my_router)
app.include_router(webchat_channel_router)
# The confirmation cards of the connector library (agents/connectors).
app.include_router(connector_confirm_router)
# The inbox (GET /inbox and /inbox/api/...), approver or admin scope and a
# signed-in user; before the chat mount.
app.include_router(inbox_page_router)
app.include_router(inbox_router)
# ABAP IDE API (/ide/api/...), developer scope; before the chat mount.
# The two routers share no path, so their order does not matter.
app.include_router(ide_review_router)
app.include_router(ide_router)
# The MCP server for Joule Work (/mcp/agents and its RFC 9728 metadata under
# /.well-known/), `joule` scope and a signed-in user; before the chat mount.
joule_mcp.install(app)
# Its OAuth authorization-server facade (agents/joule_oauth.py): anonymous.
joule_oauth.install(app)
# A refused request is a 422 that never echoes the input, on every route
# (agents/validation_errors.py): a credential pasted into a refused field
# must not come back, and a lone surrogate in it made FastAPI's own 422
# a 500.
install_validation_handler(app)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


# Serve branding assets (logo, favicon) referenced by templates/chat.html.
_STATIC_DIR = Path(__file__).resolve().parent / "static"
if _STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


# Mount the dynamic chat UI at /. The pydantic-ai chat UI uses absolute
# paths for its API (e.g. /api/configure), so it must be served from the
# root. Admin routes are registered above with prefix /admin and take
# precedence over the chat mount; so does the web chat's page at / itself.
app.mount("/", dynamic_chat_app)


if __name__ == "__main__":
    import uvicorn

    host, port = serve_address()
    print(f"Starting SAP BTP Management app on http://{host}:{port}")
    print(f"  Web chat: http://{host}:{port}/")
    print(f"  Admin: http://{host}:{port}/admin")
    uvicorn.run(app, host=host, port=port)
