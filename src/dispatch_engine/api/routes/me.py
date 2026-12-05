"""The signed-in technician's own day."""

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, status

from dispatch_engine.domain import JobStatus, local_day

from ..deps import Repository
from ..schemas import JobRead
from ..security import CurrentPrincipal

router = APIRouter(prefix="/me", tags=["technician"])


@router.get("/jobs")
async def my_jobs(principal: CurrentPrincipal, repo: Repository) -> list[JobRead]:
    """Everything still open, plus anything already finished that was booked for
    today or later (so a job just completed stays on the list), in start order."""
    if principal.technician_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="only technicians have a job list"
        )
    today = local_day(datetime.now(UTC))
    jobs = [
        j
        for j in await repo.list_jobs_for_technician(principal.technician_id)
        if j.is_open
        or (
            j.status is not JobStatus.CANCELLED
            and j.scheduled_start is not None
            and local_day(j.scheduled_start) >= today
        )
    ]
    jobs.sort(key=lambda j: (j.scheduled_start is None, j.scheduled_start or j.created_at))
    return [JobRead.from_domain(j) for j in jobs]
