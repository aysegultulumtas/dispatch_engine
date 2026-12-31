"""The signed-in technician's own day."""

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, status

from dispatch_engine.domain import OPEN_STATUSES, JobStatus, Span, local_day

from ..deps import Repository
from ..schemas import JobRead
from ..security import CurrentPrincipal

router = APIRouter(prefix="/me", tags=["technician"])


@router.get("/jobs")
async def my_jobs(principal: CurrentPrincipal, repo: Repository) -> list[JobRead]:
    """Everything still open, plus anything already finished that was booked for
    today or later (so a job just completed stays on the list), in start order."""
    me = principal.technician_id
    if me is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="only technicians have a job list"
        )
    from_today = Span(first=local_day(datetime.now(UTC)))
    jobs = await repo.list_jobs(technician_id=me, status=OPEN_STATUSES)
    jobs += await repo.list_jobs(technician_id=me, status=[JobStatus.COMPLETED], span=from_today)
    jobs.sort(key=lambda j: (j.scheduled_start is None, j.when))
    return [JobRead.from_domain(j) for j in jobs]
