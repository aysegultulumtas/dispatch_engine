"""Job use cases. Each write reads what it decides on with for_update=True and
commits once, so the check and the change happen in one transaction (see
infra/repository.py for the lock order).

Dispatchers may do everything here. A technician may read and progress only the
jobs assigned to them; anyone else's job is a 404, not a 403, so its existence
does not leak."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from dispatch_engine.domain import (
    Device,
    Job,
    JobStatus,
    Span,
    booked_by_technician,
    day_bounds,
    local_day,
)
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..deps import Engine, Repository, spellings_in_use
from ..messages import customer_messages
from ..pagination import PageParams
from ..schemas import (
    AssignRequest,
    CompanyRead,
    CustomerMessageRead,
    Day,
    FirstDay,
    IncompleteVisit,
    JobCreate,
    JobEventRead,
    JobRead,
    LastDay,
    MessageOpened,
    NoteCreate,
    ServiceReportWrite,
    ServiceSlipRead,
    TransitionRequest,
)
from ..security import CurrentPrincipal, Principal, require_staff

router = APIRouter(prefix="/jobs", tags=["jobs"])
staff_only = [Depends(require_staff)]

_TECHNICIAN_MAY = frozenset({JobStatus.EN_ROUTE, JobStatus.ON_SITE, JobStatus.COMPLETED})


async def _job_or_404(
    repo: RepositoryProtocol,
    job_id: UUID,
    principal: Principal | None = None,
    *,
    for_update: bool = False,
) -> Job:
    job = await repo.get_job(job_id, for_update=for_update)
    visible = job is not None and (
        principal is None or principal.is_staff or job.technician_id == principal.technician_id
    )
    if job is None or not visible:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
    return job


async def _known_customer(repo: RepositoryProtocol, customer_id: UUID | None) -> None:
    """A job may only point at a customer that exists; locked, so it cannot be
    removed between this check and the commit."""
    if customer_id and await repo.get_customer(customer_id, for_update=True) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="customer not found")


async def _known_device(repo: RepositoryProtocol, device_id: UUID) -> Device:
    device = await repo.get_device(device_id, for_update=True)
    if device is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="device not found")
    return device


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=staff_only)
async def create_job(payload: JobCreate, repo: Repository) -> JobRead:
    spellings = await spellings_in_use(repo)
    await _known_customer(repo, payload.customer_id)
    job = payload.to_domain()
    job.skill = spellings.spell(job.skill)
    if payload.device_id:
        job.use_device(await _known_device(repo, payload.device_id))
    await repo.add_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.get("", dependencies=staff_only)
async def list_jobs(
    repo: Repository,
    page: PageParams,
    response: Response,
    day: Annotated[
        Day | None,
        Query(description="only pending jobs and jobs scheduled that day (operating timezone)"),
    ] = None,
    unpaid: Annotated[
        bool,
        Query(description="only visits with a fee not yet fully paid, longest waiting first"),
    ] = False,
    statuses: Annotated[
        list[JobStatus] | None, Query(alias="status", description="any of these; may be repeated")
    ] = None,
    technician_id: UUID | None = None,
    customer_id: UUID | None = None,
    first: FirstDay = None,
    last: LastDay = None,
    latest: Annotated[
        bool, Query(description="the latest visit first, by the same day `from` and `to` go by")
    ] = False,
) -> list[JobRead]:
    """Oldest entry first, unless asked otherwise; every filter given must hold."""
    jobs = await repo.list_jobs(
        limit=page.fetch_limit,
        after=page.after,
        day=day_bounds(day) if day else None,
        unpaid=unpaid,
        status=statuses,
        technician_id=technician_id,
        customer_id=customer_id,
        span=Span(first, last),
        latest=latest,
    )
    by_day = unpaid or latest
    listed = page.apply(jobs, response, lambda j: (j.when if by_day else j.created_at, j.id))
    return [JobRead.from_domain(j) for j in listed]


@router.get("/{job_id}")
async def get_job(job_id: UUID, repo: Repository, principal: CurrentPrincipal) -> JobRead:
    return JobRead.from_domain(await _job_or_404(repo, job_id, principal))


@router.get("/{job_id}/events")
async def list_job_events(
    job_id: UUID, repo: Repository, principal: CurrentPrincipal
) -> list[JobEventRead]:
    """Audit trail: every status or schedule change of this job, oldest first, with its actor."""
    await _job_or_404(repo, job_id, principal)
    return [JobEventRead.from_domain(e) for e in await repo.list_job_events(job_id)]


@router.put("/{job_id}/report")
async def file_report(
    job_id: UUID, payload: ServiceReportWrite, repo: Repository, principal: CurrentPrincipal
) -> JobRead:
    """Fill in (or correct) the service slip, on site or after: by the job's own
    technician or a dispatcher."""
    job = await _job_or_404(repo, job_id, principal, for_update=True)
    job.file_report(payload.to_domain())
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.get("/{job_id}/slip")
async def service_slip(
    job_id: UUID, repo: Repository, principal: CurrentPrincipal
) -> ServiceSlipRead:
    """The job with the firm's details and the technician's name, ready to print."""
    job = await _job_or_404(repo, job_id, principal)
    company = await repo.get_company()
    technician = await repo.get_technician(job.technician_id) if job.technician_id else None
    return ServiceSlipRead(
        company=CompanyRead.from_domain(company) if company else None,
        job=JobRead.from_domain(job),
        technician_name=technician.name if technician else None,
    )


@router.post("/{job_id}/notes", status_code=status.HTTP_201_CREATED)
async def add_note(
    job_id: UUID, payload: NoteCreate, repo: Repository, principal: CurrentPrincipal
) -> JobEventRead:
    """A remark on the job's record (parts needed, customer absent...), by its
    technician or a dispatcher; it shows in the audit trail and the live feed."""
    job = await _job_or_404(repo, job_id, principal)
    event = await repo.add_note(job, payload.text)
    await repo.commit()
    return JobEventRead.from_domain(event)


@router.get("/{job_id}/message")
async def customer_message(
    job_id: UUID, repo: Repository, principal: CurrentPrincipal
) -> CustomerMessageRead | None:
    """What the customer can be told now (the appointment, that the technician is on the
    way, that it is done), or null. Nothing is sent from here: a person opens it."""
    job = await _job_or_404(repo, job_id, principal)
    message = (await customer_messages(repo, [job])).get(job.id)
    return CustomerMessageRead.from_domain(message) if message else None


@router.post("/{job_id}/messages", status_code=status.HTTP_201_CREATED)
async def record_message_opened(
    job_id: UUID, payload: MessageOpened, repo: Repository, principal: CurrentPrincipal
) -> JobEventRead:
    """Note in the history that somebody opened a message in WhatsApp; whether they then
    sent it, only WhatsApp knows."""
    job = await _job_or_404(repo, job_id, principal, for_update=True)
    event = await repo.add_message_opened(job, payload.kind)
    await repo.commit()
    return JobEventRead.from_domain(event)


@router.post("/{job_id}/dispatch", dependencies=staff_only)
async def dispatch_job(job_id: UUID, repo: Repository, engine: Engine) -> JobRead:
    """Quick dispatch: whoever can start it first. Greedy and cheap; a real solver
    must NOT run here — it belongs in the background worker (/dispatch-runs). Asked for
    this one job, so it also books one that waits for a part."""
    technicians = await repo.list_technicians(for_update=True)
    job = await _job_or_404(repo, job_id, for_update=True)
    booked = booked_by_technician(await repo.list_open_jobs())
    engine.dispatch(job, technicians, booked, not_before=datetime.now(UTC))
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.post("/{job_id}/assign", dependencies=staff_only)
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


@router.post("/{job_id}/unassign", dependencies=staff_only)
async def unassign_job(job_id: UUID, repo: Repository) -> JobRead:
    job = await _job_or_404(repo, job_id, for_update=True)
    job.unassign()
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.post("/{job_id}/transition")
async def transition_job(
    job_id: UUID, payload: TransitionRequest, repo: Repository, principal: CurrentPrincipal
) -> JobRead:
    """Field progress (en route, on site, completed) and cancellation; cancelling
    is the dispatcher's call, not the technician's."""
    if not principal.is_staff and payload.to not in _TECHNICIAN_MAY:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="dispatcher access only")
    job = await _job_or_404(repo, job_id, principal, for_update=True)
    job.transition_to(payload.to)
    await repo.update_job(job)
    if job.maintenance and job.device_id and job.completed_at:
        # The device's next date moves in the same transaction; a removed one stays.
        if device := await repo.get_device(job.device_id, for_update=True):
            device.record_maintenance(local_day(job.completed_at))
            await repo.update_device(device)
    await repo.commit()
    return JobRead.from_domain(job)


@router.post("/{job_id}/complete")
async def complete_job(job_id: UUID, repo: Repository, principal: CurrentPrincipal) -> JobRead:
    """Kept for existing clients; same as transition to completed."""
    return await transition_job(job_id, TransitionRequest(to=JobStatus.COMPLETED), repo, principal)


@router.post("/{job_id}/incomplete")
async def leave_incomplete(
    job_id: UUID, payload: IncompleteVisit, repo: Repository, principal: CurrentPrincipal
) -> JobRead:
    """End a visit that could not finish the work: nobody was in, a part is missing, or it
    takes another visit. The job is completed with that outcome, and a follow-up with the
    same details joins the queue; one that needs a part is left alone by runs until the
    office says the part is here."""
    job = await _job_or_404(repo, job_id, principal, for_update=True)
    follow_up = job.leave_incomplete(payload.outcome, payload.note)
    await repo.update_job(job)
    if payload.note:
        await repo.add_note(job, payload.note)
    await repo.add_job(follow_up)
    await repo.commit()
    return JobRead.from_domain(job)


@router.put("/{job_id}", dependencies=staff_only)
async def update_job(job_id: UUID, payload: JobCreate, repo: Repository) -> JobRead:
    """Replace a waiting or booked job's details; a booked one must still fit (409)."""
    # Customer, technician, job: the lock order every writer follows.
    spellings = await spellings_in_use(repo)
    await _known_customer(repo, payload.customer_id)
    seen = await _job_or_404(repo, job_id)
    holder = seen.technician_id
    technician = await repo.get_technician(holder, for_update=True) if holder else None
    job = await _job_or_404(repo, job_id, for_update=True)
    if job.technician_id != holder:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="the job just moved, reload it")
    booked = booked_by_technician(await repo.list_open_jobs()).get(holder, []) if holder else []
    updated = payload.to_domain()
    updated.skill = spellings.spell(updated.skill)
    if payload.device_id:
        if (payload.device_id, payload.customer_id) == (job.device_id, job.customer_id):
            updated.device_id, updated.device_label = job.device_id, job.device_label
        else:
            updated.use_device(await _known_device(repo, payload.device_id))
    job.revise(updated, technician, booked)
    await repo.update_job(job)
    await repo.commit()
    return JobRead.from_domain(job)


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=staff_only)
async def delete_job(job_id: UUID, repo: Repository) -> None:
    """Take a waiting or cancelled job off the board; its history is kept."""
    job = await _job_or_404(repo, job_id, for_update=True)
    job.ensure_removable()
    await repo.delete_job(job)
    await repo.commit()
