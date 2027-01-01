"""Collects what domain/messages.py needs to say something to each job's customer."""

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from dispatch_engine.domain import (
    OPEN_STATUSES,
    CustomerMessage,
    Job,
    JobStatus,
    Span,
    Technician,
    expected_arrival,
    local_day,
    message_for,
)
from dispatch_engine.infra.repository import Repository


async def customer_messages(repo: Repository, jobs: Sequence[Job]) -> dict[UUID, CustomerMessage]:
    """By job id, what each customer can be told now; a job with nothing to tell is missing."""
    now = datetime.now(UTC)
    company = await repo.get_company()
    holders = {job.technician_id for job in jobs if job.technician_id}
    team = {t.id: t for i in holders if (t := await repo.get_technician(i))}
    messages = {}
    for job in jobs:
        technician = team.get(job.technician_id) if job.technician_id else None
        arrival = None
        if technician and job.status is JobStatus.EN_ROUTE:
            arrival = await _arrival(repo, job, technician)
        if message := message_for(job, company, technician, arrival, now):
            messages[job.id] = message
    return messages


async def _arrival(repo: Repository, job: Job, technician: Technician) -> datetime | None:
    events = await repo.list_job_events(job.id)
    left_at = next((e.created_at for e in events if e.to_status is JobStatus.EN_ROUTE), None)
    if left_at is None or job.scheduled_start is None:
        return None
    day = local_day(job.scheduled_start)
    that_day = await repo.list_jobs(
        technician_id=technician.id,
        status=OPEN_STATUSES | {JobStatus.COMPLETED},
        span=Span(day, day),
    )
    return expected_arrival(job, technician, that_day, left_at)
