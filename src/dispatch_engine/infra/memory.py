"""Dict-backed store. Async to match the Repository protocol (see repository.py);
no real I/O happens here, the object already holds the current state in place.
Single-threaded by construction, so for_update and commit() have nothing to do."""

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from typing import Protocol
from uuid import UUID

from dispatch_engine.domain import (
    UNFINISHED_STATUSES,
    Company,
    Customer,
    Device,
    DispatchRun,
    DispatchRunStatus,
    Job,
    JobEvent,
    JobEventKind,
    JobStatus,
    Payment,
    ServiceReport,
    Technician,
)

from .repository import Keyset


class _HasKeyset(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def created_at(self) -> datetime: ...


def _page[T: _HasKeyset](items: Iterable[T], limit: int | None, after: Keyset | None) -> list[T]:
    ordered = sorted(items, key=lambda x: (x.created_at, x.id))
    if after is not None:
        ordered = [x for x in ordered if (x.created_at, x.id) > after]
    return ordered if limit is None else ordered[:limit]


class InMemoryRepository:
    def __init__(self, actor: str = "api") -> None:
        self._actor = actor
        self._customers: dict[UUID, Customer] = {}
        self._devices: dict[UUID, Device] = {}
        self._technicians: dict[UUID, Technician] = {}
        self._jobs: dict[UUID, Job] = {}
        # last persisted (status, technician, start) per job, to spot a change
        self._job_state: dict[UUID, tuple[JobStatus, UUID | None, datetime | None]] = {}
        self._job_details: dict[UUID, tuple[object, ...]] = {}  # to spot an edit
        self._job_reports: dict[UUID, ServiceReport | None] = {}  # to spot a new slip
        self._company: Company | None = None
        self._payments: dict[UUID, Payment] = {}
        self._job_events: list[JobEvent] = []
        self._dispatch_runs: dict[UUID, DispatchRun] = {}
        self._run_updated_at: dict[UUID, datetime] = {}  # mirrors the updated_at column

    async def lock_writes(self) -> None:
        pass  # one caller at a time already

    async def commit(self) -> None:
        pass

    def _with_open_jobs(self, technician: Technician) -> Technician:
        # Same derivation as the Postgres row mapping: the slot count comes from the jobs.
        technician.job_ids = [
            j.id for j in self._jobs.values() if j.technician_id == technician.id and j.is_open
        ]
        return technician

    async def add_technician(self, technician: Technician) -> Technician:
        self._technicians[technician.id] = technician
        return technician

    async def get_technician(
        self, technician_id: UUID, *, for_update: bool = False
    ) -> Technician | None:
        technician = self._technicians.get(technician_id)
        return self._with_open_jobs(technician) if technician else None

    async def list_technicians(
        self, limit: int | None = None, after: Keyset | None = None, *, for_update: bool = False
    ) -> list[Technician]:
        return [self._with_open_jobs(t) for t in _page(self._technicians.values(), limit, after)]

    async def update_technician(self, technician: Technician) -> None:
        self._technicians[technician.id] = technician

    async def delete_technician(self, technician: Technician) -> None:
        del self._technicians[technician.id]

    async def add_customer(self, customer: Customer) -> Customer:
        self._customers[customer.id] = customer
        return customer

    async def get_customer(self, customer_id: UUID, *, for_update: bool = False) -> Customer | None:
        return self._customers.get(customer_id)

    async def list_customers(
        self, limit: int | None = None, after: Keyset | None = None
    ) -> list[Customer]:
        return _page(self._customers.values(), limit, after)

    async def update_customer(self, customer: Customer) -> None:
        self._customers[customer.id] = customer

    async def delete_customer(self, customer: Customer) -> None:
        del self._customers[customer.id]
        self._devices = {k: d for k, d in self._devices.items() if d.customer_id != customer.id}

    async def list_jobs_for_customer(self, customer_id: UUID) -> list[Job]:
        return [j for j in self._jobs.values() if j.customer_id == customer_id]

    async def add_device(self, device: Device) -> Device:
        self._devices[device.id] = device
        return device

    async def get_device(self, device_id: UUID, *, for_update: bool = False) -> Device | None:
        return self._devices.get(device_id)

    async def list_devices(
        self,
        limit: int | None = None,
        after: Keyset | None = None,
        customer_id: UUID | None = None,
    ) -> list[Device]:
        devices = self._devices.values()
        mine = [d for d in devices if customer_id is None or d.customer_id == customer_id]
        return _page(mine, limit, after)

    async def update_device(self, device: Device) -> None:
        self._devices[device.id] = device

    async def delete_device(self, device: Device) -> None:
        del self._devices[device.id]

    async def list_due_devices(self, by: date, limit: int) -> list[tuple[Device, Customer]]:
        due = sorted(
            (d.next_due_on, d.id, d) for d in self._devices.values() if d.next_due_on is not None
        )
        return [(d, self._customers[d.customer_id]) for on, _, d in due if on <= by][:limit]

    async def list_unfinished_jobs_for_devices(self, device_ids: Sequence[UUID]) -> list[Job]:
        wanted = set(device_ids)
        return [
            j
            for j in self._jobs.values()
            if j.device_id in wanted and j.status in UNFINISHED_STATUSES
        ]

    async def add_job(self, job: Job) -> Job:
        self._jobs[job.id] = job
        self._job_state[job.id] = (job.status, job.technician_id, job.scheduled_start)
        self._job_details[job.id] = job.details()
        self._job_reports[job.id] = job.report
        self._job_events.append(
            JobEvent(
                job_id=job.id,
                kind=JobEventKind.CREATED,
                from_status=job.status,
                to_status=job.status,
                technician_id=job.technician_id,
                scheduled_start=job.scheduled_start,
                actor=self._actor,
                seq=len(self._job_events) + 1,
            )
        )
        return job

    async def get_job(self, job_id: UUID, *, for_update: bool = False) -> Job | None:
        return self._jobs.get(job_id)

    async def list_jobs(
        self,
        limit: int | None = None,
        after: Keyset | None = None,
        day: tuple[datetime, datetime] | None = None,
        unpaid: bool = False,
    ) -> list[Job]:
        jobs: Iterable[Job] = self._jobs.values()
        if unpaid:
            visited = (JobStatus.ON_SITE, JobStatus.COMPLETED)
            jobs = [j for j in jobs if j.status in visited and j.balance_kurus > 0]
        if day is not None:
            jobs = [
                j
                for j in jobs
                if j.status is JobStatus.PENDING
                or (j.scheduled_start is not None and day[0] <= j.scheduled_start < day[1])
            ]
        return _page(jobs, limit, after)

    async def list_open_jobs(self) -> list[Job]:
        return [j for j in self._jobs.values() if j.is_open]

    async def list_jobs_for_technician(self, technician_id: UUID) -> list[Job]:
        return [j for j in self._jobs.values() if j.technician_id == technician_id]

    async def update_job(self, job: Job) -> None:
        self._jobs[job.id] = job  # already the same object; kept for interface parity
        previous_status, previous_tech, previous_start = self._job_state[job.id]
        kind: JobEventKind | None = None
        if job.status is not previous_status:
            kind = JobEventKind.STATUS_CHANGED
        elif (previous_tech, previous_start) != (job.technician_id, job.scheduled_start):
            kind = JobEventKind.RESCHEDULED
        elif self._job_reports[job.id] != job.report:
            kind = JobEventKind.REPORTED
        elif self._job_details[job.id] != job.details():
            kind = JobEventKind.EDITED
        self._job_details[job.id] = job.details()
        self._job_reports[job.id] = job.report
        if kind is not None:
            self._job_events.append(
                JobEvent(
                    job_id=job.id,
                    kind=kind,
                    from_status=previous_status,
                    to_status=job.status,
                    technician_id=job.technician_id,
                    from_technician_id=previous_tech,
                    scheduled_start=job.scheduled_start,
                    actor=self._actor,
                    seq=len(self._job_events) + 1,
                )
            )
        self._job_state[job.id] = (job.status, job.technician_id, job.scheduled_start)

    async def get_jobs(self, job_ids: Sequence[UUID]) -> list[Job]:
        return [self._jobs[i] for i in job_ids if i in self._jobs]

    async def add_payment(self, job: Job, payment: Payment) -> None:
        self._payments[payment.id] = payment
        self._payment_event(job, payment, JobEventKind.PAID)

    async def get_payment(self, payment_id: UUID) -> Payment | None:
        return self._payments.get(payment_id)

    async def list_job_payments(self, job_id: UUID) -> list[Payment]:
        return _page([p for p in self._payments.values() if p.job_id == job_id], None, None)

    async def list_payments(
        self,
        since: date,
        limit: int | None = None,
        after: Keyset | None = None,
    ) -> list[Payment]:
        return _page([p for p in self._payments.values() if p.received_on >= since], limit, after)

    async def delete_payment(self, job: Job, payment: Payment) -> None:
        del self._payments[payment.id]
        self._payment_event(job, payment, JobEventKind.PAYMENT_REMOVED)

    def _payment_event(self, job: Job, payment: Payment, kind: JobEventKind) -> None:
        self._job_events.append(
            JobEvent(
                job_id=job.id,
                kind=kind,
                from_status=job.status,
                to_status=job.status,
                technician_id=job.technician_id,
                from_technician_id=job.technician_id,
                scheduled_start=job.scheduled_start,
                note=f"{payment.method.value} {payment.amount_kurus}",
                actor=self._actor,
                seq=len(self._job_events) + 1,
            )
        )

    async def delete_job(self, job: Job) -> None:
        del self._jobs[job.id]
        self._job_events.append(
            JobEvent(
                job_id=job.id,
                kind=JobEventKind.DELETED,
                from_status=job.status,
                to_status=job.status,
                technician_id=job.technician_id,
                from_technician_id=job.technician_id,
                actor=self._actor,
                seq=len(self._job_events) + 1,
            )
        )

    async def add_note(self, job: Job, text: str) -> JobEvent:
        event = JobEvent(
            job_id=job.id,
            kind=JobEventKind.NOTE_ADDED,
            from_status=job.status,
            to_status=job.status,
            technician_id=job.technician_id,
            from_technician_id=job.technician_id,
            scheduled_start=job.scheduled_start,
            note=text,
            actor=self._actor,
            seq=len(self._job_events) + 1,
        )
        self._job_events.append(event)
        return event

    async def list_job_events(self, job_id: UUID) -> list[JobEvent]:
        return [e for e in self._job_events if e.job_id == job_id]

    async def list_job_events_after(
        self, seq: int, limit: int, technician_id: UUID | None = None
    ) -> list[JobEvent]:
        return [
            e
            for e in self._job_events
            if e.seq > seq
            and (technician_id is None or technician_id in (e.technician_id, e.from_technician_id))
        ][:limit]

    async def latest_job_event_seq(self) -> int:
        return len(self._job_events)

    async def get_company(self) -> Company | None:
        return self._company

    async def save_company(self, company: Company) -> None:
        self._company = company

    async def add_dispatch_run(self, run: DispatchRun) -> DispatchRun:
        self._dispatch_runs[run.id] = run
        self._run_updated_at[run.id] = run.created_at
        return run

    async def list_dispatch_runs(self, limit: int) -> list[DispatchRun]:
        newest = sorted(self._dispatch_runs.values(), key=lambda r: (r.created_at, r.id))
        return newest[::-1][:limit]

    async def get_dispatch_run(self, run_id: UUID) -> DispatchRun | None:
        return self._dispatch_runs.get(run_id)

    async def update_dispatch_run(self, run: DispatchRun) -> None:
        self._dispatch_runs[run.id] = run  # already the same object; kept for interface parity
        self._run_updated_at[run.id] = datetime.now(UTC)

    async def list_stale_dispatch_runs(
        self, status: DispatchRunStatus, not_updated_since: datetime
    ) -> list[DispatchRun]:
        return [
            run
            for run in self._dispatch_runs.values()
            if run.status is status and self._run_updated_at[run.id] < not_updated_since
        ]

    async def delete_finished_dispatch_runs(self, before: datetime) -> int:
        finished = (DispatchRunStatus.SUCCEEDED, DispatchRunStatus.FAILED)
        stale = [
            run.id
            for run in self._dispatch_runs.values()
            if run.status in finished and self._run_updated_at[run.id] < before
        ]
        for run_id in stale:
            del self._dispatch_runs[run_id]
            del self._run_updated_at[run_id]
        return len(stale)
