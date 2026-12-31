from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated
from uuid import UUID

import anyio
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from dispatch_engine.domain import DispatchRun, DispatchRunStatus
from dispatch_engine.infra.repository import Repository as RepositoryProtocol
from dispatch_engine.worker.tasks import enqueue_dispatch

from ..deps import DispatchQueue, Repository
from ..schemas import DispatchRunRead, RunJob
from ..security import require_staff

log = structlog.get_logger(__name__)

router = APIRouter(
    prefix="/dispatch-runs", tags=["dispatch"], dependencies=[Depends(require_staff)]
)

EVENT_POLL_INTERVAL = 1.0  # seconds between status checks while streaming
EVENT_STREAM_TIMEOUT = timedelta(minutes=10)  # a client never holds a connection longer
_TERMINAL = (DispatchRunStatus.SUCCEEDED, DispatchRunStatus.FAILED)


async def _run_or_404(repo: RepositoryProtocol, run_id: UUID) -> DispatchRun:
    run = await repo.get_dispatch_run(run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="dispatch run not found")
    return run


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def create_dispatch_run(repo: Repository, queue: DispatchQueue) -> DispatchRunRead:
    run = await repo.add_dispatch_run(DispatchRun())
    await repo.commit()  # the worker must be able to read the run before it is enqueued
    # enqueue talks to Redis synchronously; run it off the event loop so a
    # slow/unavailable broker doesn't stall every other request being served.
    try:
        await anyio.to_thread.run_sync(enqueue_dispatch, queue, run.id)
    except RedisError:
        # The row is already committed. Left "queued" it would wait for the hourly
        # sweep while the user, having seen an error, starts another: close it.
        log.warning("dispatch run not queued", run_id=str(run.id), exc_info=True)
        run.start()  # the domain only fails a run that has started
        run.fail("queue unavailable")
        await repo.update_dispatch_run(run)
        await repo.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the queue is unavailable, try again in a moment",
        ) from None
    return DispatchRunRead.from_domain(run)


@router.get("")
async def list_dispatch_runs(
    repo: Repository, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[DispatchRunRead]:
    """The most recent runs, newest first (finished ones are swept after 30 days)."""
    return [DispatchRunRead.from_domain(r) for r in await repo.list_dispatch_runs(limit)]


@router.get("/{run_id}")
async def get_dispatch_run(run_id: UUID, repo: Repository) -> DispatchRunRead:
    return DispatchRunRead.from_domain(await _run_or_404(repo, run_id))


@router.get("/{run_id}/jobs")
async def list_run_jobs(run_id: UUID, repo: Repository) -> list[RunJob]:
    """The jobs the run mentions, booked or not, to put a title to their ids. One
    removed since is left out."""
    run = await _run_or_404(repo, run_id)
    return [RunJob.from_domain(job) for job in await repo.get_jobs(list(run.job_ids()))]


@router.get("/{run_id}/events", response_class=StreamingResponse)
async def stream_dispatch_run(run_id: UUID, repo: Repository) -> StreamingResponse:
    """Server-Sent Events: the current state, then one event per status change;
    closes after a terminal status. Same JSON as GET /dispatch-runs/{id}, which
    stays available for plain polling."""
    run = await _run_or_404(repo, run_id)
    await repo.commit()
    return StreamingResponse(
        _events(repo, run), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )


async def _events(repo: RepositoryProtocol, run: DispatchRun) -> AsyncIterator[str]:
    # One request-scoped session polls the database; FastAPI keeps yield
    # dependencies open until the streamed response has finished.
    deadline = anyio.current_time() + EVENT_STREAM_TIMEOUT.total_seconds()
    last: DispatchRunStatus | None = None
    while True:
        if run.status is not last:
            yield f"data: {DispatchRunRead.from_domain(run).model_dump_json()}\n\n"
            last = run.status
        if run.status in _TERMINAL or anyio.current_time() >= deadline:
            return
        # Don't pin a pooled connection while the stream waits. Both database calls
        # are shielded: cut off midway, the connection would return to the pool
        # broken (see events.py).
        with anyio.CancelScope(shield=True):
            await repo.commit()
        await anyio.sleep(EVENT_POLL_INTERVAL)
        with anyio.CancelScope(shield=True):
            current = await repo.get_dispatch_run(run.id)
        if current is None:  # swept away mid-stream; nothing more will happen
            return
        run = current
