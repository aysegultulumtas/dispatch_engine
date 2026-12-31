"""Money collected for visits. The fee comes from the service report; each payment
is its own record, and a mistaken one is removed, never edited."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from dispatch_engine.domain import Job, Payment, local_day
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..deps import Repository
from ..pagination import ByDayAndMoment
from ..schemas import (
    CollectedPayment,
    Day,
    JobRead,
    MoneySummaryRead,
    PaymentCreate,
    PaymentRead,
)
from ..security import CurrentPrincipal, Principal, require_staff

router = APIRouter(tags=["payments"])

RECENT = timedelta(days=29)  # with today: the last 30 days
Since = Annotated[
    Day | None, Query(description="received on or after this day; default: last 30 days")
]


def _recent(since: date | None) -> date:
    return since or local_day(datetime.now(UTC)) - RECENT


async def _job_or_404(
    repo: RepositoryProtocol, job_id: UUID, principal: Principal, *, for_update: bool = False
) -> Job:
    """The job's own technician or a dispatcher; anyone else's is a 404."""
    job = await repo.get_job(job_id, for_update=for_update)
    if job is None or not (principal.is_staff or job.technician_id == principal.technician_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="job not found")
    return job


@router.post("/jobs/{job_id}/payments", status_code=status.HTTP_201_CREATED)
async def record_payment(
    job_id: UUID, payload: PaymentCreate, repo: Repository, principal: CurrentPrincipal
) -> JobRead:
    """Record money received for a visit; at most what is still owed. A
    technician's payment is dated today; the office may date one back."""
    today = local_day(datetime.now(UTC))
    received_on = payload.received_on if principal.is_staff else None
    if received_on and received_on > today:
        raise HTTPException(status_code=422, detail="received_on cannot be in the future")
    job = await _job_or_404(repo, job_id, principal, for_update=True)
    job.record_payment(payload.amount_kurus)
    await repo.add_payment(
        job,
        Payment(
            job_id=job.id,
            amount_kurus=payload.amount_kurus,
            method=payload.method,
            received_on=received_on or today,
            note=(payload.note or "").strip() or None,
            recorded_by=principal.actor,
        ),
    )
    await repo.commit()
    return JobRead.from_domain(job)


@router.get("/jobs/{job_id}/payments")
async def job_payments(
    job_id: UUID, repo: Repository, principal: CurrentPrincipal
) -> list[PaymentRead]:
    await _job_or_404(repo, job_id, principal)
    return [PaymentRead.from_domain(p) for p in await repo.list_job_payments(job_id)]


@router.delete(
    "/jobs/{job_id}/payments/{payment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_staff)],
)
async def remove_payment(
    job_id: UUID, payment_id: UUID, repo: Repository, principal: CurrentPrincipal
) -> None:
    """Take back a payment entered by mistake; the job history keeps both."""
    job = await _job_or_404(repo, job_id, principal, for_update=True)
    payment = await repo.get_payment(payment_id)
    if payment is None or payment.job_id != job.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="payment not found")
    job.remove_payment(payment)
    await repo.delete_payment(job, payment)
    await repo.commit()


@router.get("/payments/summary", dependencies=[Depends(require_staff)])
async def money_summary(repo: Repository, since: Since = None) -> MoneySummaryRead:
    """What is owed today over all visits, and what came in, by method."""
    return MoneySummaryRead.from_domain(await repo.money_summary(_recent(since)))


@router.get("/payments", dependencies=[Depends(require_staff)])
async def collected(
    repo: Repository, page: ByDayAndMoment, response: Response, since: Since = None
) -> list[CollectedPayment]:
    """What has been collected, the latest money first, with the job it paid for."""
    payments = page.apply(
        await repo.list_payments(_recent(since), limit=page.fetch_limit, after=page.after),
        response,
        lambda p: (p.received_on, p.created_at, p.id),
    )
    jobs = {j.id: j for j in await repo.get_jobs([p.job_id for p in payments])}
    return [
        CollectedPayment(
            **PaymentRead.from_domain(p).model_dump(),
            job_title=jobs[p.job_id].title,
            customer_name=jobs[p.job_id].customer_name,
        )
        for p in payments
    ]
