"""RQ task: runs a queued DispatchRun to completion.

Runs in the worker process (see docker-compose.yml's `worker` service), never in
the API's event loop — see api/routes/jobs.py's dispatch_job for why a real
solver (Faz 9) cannot run inline. asyncio.run() gives each invocation its own
event loop, so worker_sessions() owns a private engine via NullPool rather than
reusing api's module-level engine (infra/db.py) — an asyncpg connection pool
tied to a dead event loop breaks the next call (same reasoning as
tests/test_postgres_repository.py's session fixture).
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import structlog
from rq import Queue, Retry, get_current_job
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.domain import (
    Assignment,
    DispatchEngine,
    DispatchRunStatus,
    DomainError,
    JobStatus,
    Unplaced,
    UnplacedReason,
    booked_by_technician,
)
from dispatch_engine.infra.db import DATABASE_URL
from dispatch_engine.infra.postgres import PostgresRepository

log = structlog.get_logger(__name__)

# Raised by a broken connection, not by a bad job. Retried by RQ (see enqueue_dispatch);
# anything else is a logic error and retrying it would just repeat it.
_RETRYABLE = (OSError, ConnectionError, TimeoutError)


def enqueue_dispatch(queue: Queue, run_id: UUID) -> None:
    """RQ job id == our run id: re-enqueueing the same run (API retry, maintenance
    sweep) overwrites rather than duplicates, and run_dispatch is a no-op once the
    run is terminal."""
    queue.enqueue(
        run_dispatch, str(run_id), job_id=str(run_id), retry=Retry(max=2, interval=[10, 30])
    )


@asynccontextmanager
async def worker_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Session factory on a private NullPool engine, disposed when the task ends."""
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool, hide_parameters=True)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def run_dispatch(run_id: str) -> None:
    structlog.contextvars.bind_contextvars(run_id=run_id)
    try:
        asyncio.run(_run_dispatch(run_id))
    finally:
        structlog.contextvars.unbind_contextvars("run_id")


async def _run_dispatch(run_id: str) -> None:
    async with worker_sessions() as session_maker, session_maker() as session:
        repo = PostgresRepository(session, actor=f"worker:{run_id}")
        run = await repo.get_dispatch_run(UUID(run_id))
        if run is None or run.status in (DispatchRunStatus.SUCCEEDED, DispatchRunStatus.FAILED):
            log.info("dispatch run skipped", reason="unknown or already finished")
            return  # idempotent: unknown run, or already terminal — nothing to do

        # RUNNING on entry means an earlier attempt hit a transient error and RQ
        # is retrying it (see the except branch): carry on instead of starting over.
        if run.status is DispatchRunStatus.QUEUED:
            run.start()
            await repo.update_dispatch_run(run)
            await repo.commit()

        try:
            now = datetime.now(UTC)
            # Plan on a snapshot without holding locks: solving can take a while
            # and request handlers must not queue up behind it.
            plan = DispatchEngine().dispatch_all(
                await repo.list_jobs(status=[JobStatus.PENDING]),
                await repo.list_technicians(),
                booked_by_technician(await repo.list_open_jobs()),
                not_before=now,
            )
            await repo.commit()  # end the snapshot's read transaction
            applied, changed = await _apply(repo, plan.assignments, now)
            report = replace(plan.report, unplaced=[*plan.report.unplaced, *changed])
            run.succeed(applied, report)
            await repo.update_dispatch_run(run)
            await repo.commit()
            log.info(
                "dispatch run succeeded",
                planned=len(plan.assignments),
                assigned=len(applied),
                baseline=report.baseline_placed,
                solver="vrptw",
            )
        except Exception as exc:
            await session.rollback()  # nothing from a half-applied plan survives
            rq_job = get_current_job()
            retryable = isinstance(exc, _RETRYABLE)
            if retryable and rq_job is not None and (rq_job.retries_left or 0) > 0:
                # RQ runs this again, and a run closed as failed would make that
                # attempt a no-op. Leave it running; the next attempt resumes it.
                log.warning("dispatch run hit a transient error, retrying", error=str(exc))
                raise
            run.fail(str(exc))
            await repo.update_dispatch_run(run)
            await repo.commit()
            log.exception("dispatch run failed", retryable=retryable)
            if rq_job is not None:
                rq_job.retries_left = 0  # final: a logic error is never worth a retry
            raise


async def _apply(
    repo: PostgresRepository, plan: list[Assignment], now: datetime
) -> tuple[list[Assignment], list[Unplaced]]:
    """Re-check the plan against the current state under locks and write it in one
    transaction. Whatever changed while solving (a job dispatched by hand, a
    technician deactivated) wins; that assignment is dropped and reported, the
    rest still land."""
    technicians = {t.id: t for t in await repo.list_technicians(for_update=True)}
    booked = booked_by_technician(await repo.list_open_jobs())
    applied: list[Assignment] = []
    changed: list[Unplaced] = []
    for assignment in plan:
        job = await repo.get_job(assignment.job_id, for_update=True)
        technician = technicians.get(assignment.technician_id)
        start = assignment.scheduled_start
        if job is None or technician is None or start is None:
            continue
        if not job.can_be_planned:
            now_is = "waiting for a part" if job.status is JobStatus.PENDING else job.status
            changed.append(_changed(job.id, f"it was {now_is} by the time the plan was saved"))
            continue
        try:
            technician.take(job, start, booked[technician.id], not_before=now)
        except DomainError as exc:
            log.info("planned assignment no longer fits", job_id=str(job.id), reason=str(exc))
            changed.append(_changed(job.id, str(exc)))
            continue
        booked[technician.id].append(job)
        await repo.update_job(job)
        applied.append(assignment)
    return applied, changed


def _changed(job_id: UUID, why: str) -> Unplaced:
    return Unplaced(job_id, UnplacedReason.CHANGED_DURING_RUN, f"Planned, but not saved: {why}.")
