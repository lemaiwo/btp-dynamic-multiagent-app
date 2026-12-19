"""What a clock or a restart leaves of workflow approvals: expiry, the startup
sweep and the shutdown cancel.

Split out of ``agents/workflow_approvals.py`` (which re-exports every name
here, so callers keep ``workflow_approvals.expire_due`` and the rest). Every
helper of that module is reached as ``wa.<name>`` at call time, never
imported by name: a test (or a later patch) that replaces
``workflow_approvals.settle_run`` or ``_apply_rejection`` reaches these
passes too. Applies to both waiting kinds (``approval`` and ``input``).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from agents import workflow_approvals as wa
from agents.db import (
    SessionLocal,
    WorkflowStepRun,
    finish_workflow_approval_resume,
    get_workflow_run,
    interrupt_open_parts,
    interrupt_stalled_item,
    list_expired_workflow_approvals,
    list_resuming_workflow_approvals,
    list_unsettled_rejections,
    list_waiting_runs_to_settle,
    run_has_open_approvals,
)
from agents.errors import exception_class

logger = logging.getLogger("agents.workflow_approvals")


async def expire_due(now: datetime | None = None) -> int:
    """Decide every waiting approval past its ``expires_at`` as ``expired``.

    Same effect as a rejection, with no ``decided_by``. Called from the
    app's daily retention pass. Then completes the rejections a failure cut
    short (``finish_rejections``) and settles the waiting runs nothing will
    settle any more (``settle_waiting_runs``). Never raises (but
    cancellation); answers how many expired.
    """
    now = now or datetime.now(timezone.utc)
    try:
        async with SessionLocal() as session:
            due = [row.id for row in await list_expired_workflow_approvals(session, now)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow approval expiry could not read (%s)", type(exc).__name__)
        return 0
    expired = 0
    for approval_id in due:
        try:
            await wa.decide(approval_id, "expire", None)
            expired += 1
        except (wa.AlreadyDecided, wa.ApprovalNotFound):
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workflow approval %s could not expire (%s)",
                           approval_id, type(exc).__name__)
    await finish_rejections(now)
    await settle_waiting_runs()
    return expired


async def settle_waiting_runs() -> int:
    """Settle every ``waiting`` run with no open approval and no unfinished
    rejection (``db.list_waiting_runs_to_settle``): a settle that failed
    after its last approval closed would leave it ``waiting`` for good, and
    the admin pages poll a waiting run. Answers how many were settled.
    Never raises (but cancellation).
    """
    try:
        async with SessionLocal() as session:
            run_ids = await list_waiting_runs_to_settle(session)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Waiting workflow runs could not be read (%s)",
                       exception_class(exc))
        return 0
    settled = 0
    for run_id in run_ids:
        try:
            await wa.settle_run(run_id)
            settled += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workflow run %s could not be settled (%s)",
                           run_id, exception_class(exc))
    if settled:
        logger.info("Settled %d waiting workflow run(s) with nothing left open", settled)
    return settled


async def finish_rejections(
    now: datetime | None = None, *, grace: timedelta | None = None
) -> int:
    """Complete the rejections a failure cut short; answers how many.

    A rejected or expired approval decided at least ``SETTLE_GRACE`` before
    ``now`` whose step run, item run or (main line) run still says
    ``waiting``: the decision was stored but acting on it failed (``decide``
    logged it). The grace keeps a decision that is still being acted on out.
    A step still ``waiting`` gets the whole rejection again; a step already
    closed only its item (or run), so no skipped step is written twice. Run
    by ``expire_due`` (the retention pass) with the grace, and by
    ``sweep_resuming_at_startup`` with ``grace=timedelta(0)``: at startup no
    decision of this process is in flight. Never raises (but cancellation).
    """
    now = now or datetime.now(timezone.utc)
    if grace is None:
        grace = wa.SETTLE_GRACE
    try:
        async with SessionLocal() as session:
            rows = [wa._snap(r) for r in
                    await list_unsettled_rejections(session, now - grace)]
            steps = {}
            for snap in rows:
                step_row = await session.get(WorkflowStepRun, snap.step_run_id)
                steps[snap.id] = step_row is not None and step_row.status == "waiting"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unfinished workflow rejections could not be read (%s)",
                       exception_class(exc))
        return 0
    finished = 0
    for snap in rows:
        try:
            await wa._apply_rejection(snap, expired=snap.status == "expired",
                                      step=steps[snap.id])
            finished += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Approval %s: the rejection could not be finished (%s)",
                           snap.id, exception_class(exc))
    if finished:
        logger.info("Finished %d workflow approval rejection(s) left unfinished",
                    finished)
    return finished


async def sweep_resuming_at_startup() -> int:
    """Close the continuations a restart cut off; answers how many.

    Each approved approval whose continuation is still marked running: the
    continuation is marked finished; its item's (or, on the main line, its
    run's) ``running`` item and step rows ``interrupted``, and its item too
    when it still says ``waiting`` with no ``waiting`` approval of its own
    (the decision was committed, the continuation never started); a
    main-line run with nothing else open ``interrupted`` too; then the run
    is settled. Runs that only wait are untouched. Then, with no grace (no
    decision of this process is in flight), the rejections a failure cut
    short are completed and the waiting runs with nothing open settled.
    Never raises (but cancellation).
    """
    try:
        async with SessionLocal() as session:
            rows = [wa._snap(r) for r in await list_resuming_workflow_approvals(session)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow approval startup sweep could not read (%s)",
                       type(exc).__name__)
        return 0
    from agents import workflow_runner as runner

    swept = 0
    for snap in rows:
        run_id = snap.workflow_run_id
        try:
            async with SessionLocal() as session:
                await finish_workflow_approval_resume(session, snap.id)
            async with SessionLocal() as session:
                await interrupt_open_parts(
                    session, run_id, error=wa.RESTART_TEXT, item_run_id=snap.item_run_id,
                )
                if snap.item_run_id is not None:
                    # The decision's commit came, the continuation never set
                    # the item `running`: it still says `waiting`.
                    await interrupt_stalled_item(session, snap.item_run_id,
                                                 error=wa.RESTART_TEXT)
                open_now = await run_has_open_approvals(session, run_id)
                run = await get_workflow_run(session, run_id)
                run_status = run.status if run is not None else None
            if (snap.item_run_id is None and not open_now
                    and run_status in wa._SETTLEABLE):
                await runner._finalize(run_id, status="interrupted",
                                       error=wa.RESTART_RUN_TEXT)
            await wa.settle_run(run_id)
            swept += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Approval %s: startup sweep failed (%s)",
                           snap.id, type(exc).__name__)
    if swept:
        logger.info("Closed %d approval continuation(s) cut off by a restart", swept)
    # No decision of this process is in flight yet: no grace.
    await finish_rejections(grace=timedelta(0))
    await settle_waiting_runs()
    return swept


async def cancel_all() -> None:
    """Cancel every continuation in flight and wait for it to record itself."""
    tasks = [t for t in wa._tasks if not t.done()]
    if not tasks:
        return
    logger.info("Cancelling %d workflow approval continuation(s) for shutdown",
                len(tasks))
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
