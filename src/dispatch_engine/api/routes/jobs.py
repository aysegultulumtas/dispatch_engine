"""Job use cases. Each write reads what it decides on with for_update=True and
commits once, so the check and the change happen in one transaction (see
infra/repository.py for the lock order)."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, status

from dispatch_engine.domain import Job, JobStatus, booked_by_technician
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..deps import Engine, Repository
from ..pagination import PageParams
from ..schemas import AssignRequest, JobCreate, JobEventRead, JobRead, TransitionRequest

router = APIRouter(prefix="/jobs", tags=["jobs"])


async def _job_or_404(repo: RepositoryProtocol, job_id: UUID, *, for_update: bool = False) -> Job:
    job = await repo.get_job(job_id, for_update=for_update)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
    return job


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_job(payload: JobCreate, repo: Repository) -> JobRead:
    job = await repo.add_job(payload.to_domain())
    await repo.commit()
    return JobRead.from_domain(job)


@router.get("")
async def list_jobs(repo: Repository, page: PageParams, response: Response) -> list[JobRead]:
    jobs = await repo.list_jobs(limit=page.fetch_limit, after=page.after)
    return [JobRead.from_domain(j) for j in page.apply(jobs, response)]


@router.get("/{job_id}")
async def get_job(job_id: UUID, repo: Repository) -> JobRead:
    return JobRead.from_domain(await _job_or_404(repo, job_id))


@router.get("/{job_id}/events")
async def list_job_events(job_id: UUID, repo: Repository) -> list[JobEventRead]:
    """Audit trail: every status or schedule change of this job, oldest first, with its actor."""
    await _job_or_404(repo, job_id)
    return [JobEventRead.from_domain(e) for e in await repo.list_job_events(job_id)]


@router.post("/{job_id}/dispatch")
async def dispatch_job(job_id: UUID, repo: Repository, engine: Engine) -> JobRead:
    """Quick dispatch: whoever can start it first. Greedy and cheap; a real solver
    must NOT run here — it belongs in the background worker (/dispatch-runs)."""
    technicians = await repo.list_technicians(for_update=True)
    job = await _job_or_404(repo, job_id, for_update=True)
    booked = booked_by_technician(await repo.list_open_jobs())
    engine.dispatch(job, technicians, booked, not_before=datetime.now(UTC))
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.post("/{job_id}/assign")
async def assign_job(job_id: UUID, payload: AssignRequest, repo: Repository) -> JobRead:
    """Manual placement (drag and drop): the server re-checks every rule."""
    technician = await repo.get_technician(payload.technician_id, for_update=True)
    if technician is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="technician not found")
    job = await _job_or_404(repo, job_id, for_update=True)
    booked = booked_by_technician(await repo.list_open_jobs()).get(technician.id, [])
    technician.take(job, payload.scheduled_start, booked, not_before=datetime.now(UTC))
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.post("/{job_id}/unassign")
async def unassign_job(job_id: UUID, repo: Repository) -> JobRead:
    job = await _job_or_404(repo, job_id, for_update=True)
    job.unassign()
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.post("/{job_id}/transition")
async def transition_job(job_id: UUID, payload: TransitionRequest, repo: Repository) -> JobRead:
    """Field progress (en route, on site, completed) and cancellation."""
    job = await _job_or_404(repo, job_id, for_update=True)
    job.transition_to(payload.to)
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.post("/{job_id}/complete")
async def complete_job(job_id: UUID, repo: Repository) -> JobRead:
    """Kept for existing clients; same as transition to completed."""
    return await transition_job(job_id, TransitionRequest(to=JobStatus.COMPLETED), repo)
