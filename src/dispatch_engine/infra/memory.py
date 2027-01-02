"""Dict-backed store. Async to match the Repository protocol (see repository.py);
no real I/O happens here, the object already holds the current state in place.
Single-threaded by construction, so for_update and commit() have nothing to do."""

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from dispatch_engine.domain import (
    BUSIEST_CUSTOMERS,
    UNFINISHED_STATUSES,
    Company,
    Customer,
    CustomerTally,
    Device,
    DispatchRun,
    DispatchRunStatus,
    Job,
    JobEvent,
    JobEventKind,
    JobReport,
    JobStatus,
    Leave,
    MessageKind,
    MoneySummary,
    Payment,
    PaymentMethod,
    ReportLine,
    ReportRow,
    ReportTotals,
    ServiceReport,
    ServiceType,
    Span,
    Technician,
    day_bounds,
    last_days,
    local_day,
)

from .accounts import InMemoryAccountStore
from .repository import EVER, Keyset, Search, by_created


def _page[T](
    items: Iterable[T],
    limit: int | None,
    after: tuple[Any, ...] | None,
    position: Callable[[T], tuple[Any, ...]],
    *,
    descending: bool = False,
) -> list[T]:
    ordered = sorted(items, key=position, reverse=descending)
    if after is not None:
        ordered = [
            x for x in ordered if (position(x) < after if descending else position(x) > after)
        ]
    return ordered if limit is None else ordered[:limit]


_ALPHABET = " abcçdefgğhıijklmnoöpqrsştuüvwxyz"


def _alphabetical(name: str) -> list[int]:
    """Turkish order, near enough for made-up names (Postgres has the real one)."""
    lower = name.replace("I", "ı").replace("İ", "i").lower()
    return [_ALPHABET.find(c) if c in _ALPHABET else ord(c) + 100 for c in lower]


def _within(span: Span, job: Job) -> bool:
    day = local_day(job.when)
    return (span.first is None or span.first <= day) and (span.last is None or day <= span.last)


def _owes(job: Job) -> bool:
    visited = job.status in (JobStatus.ON_SITE, JobStatus.COMPLETED)
    return visited and job.balance_kurus > 0


def _line(key: str, name: str | None, jobs: Sequence[Job]) -> ReportLine:
    done = [j for j in jobs if j.is_done]
    return ReportLine(
        key,
        name,
        jobs=len(jobs),
        completed=len(done),
        incomplete=sum(j.outcome is not None for j in jobs),
        ahead=sum(j.status in UNFINISHED_STATUSES for j in jobs),
        done_minutes=sum(j.duration_min for j in done),
    )


class InMemoryRepository:
    def __init__(self, actor: str = "api", accounts: InMemoryAccountStore | None = None) -> None:
        self._actor = actor
        self._accounts = accounts
        self._customers: dict[UUID, Customer] = {}
        self._devices: dict[UUID, Device] = {}
        self._technicians: dict[UUID, Technician] = {}
        self._jobs: dict[UUID, Job] = {}
        # last persisted (status, technician, start) per job, to spot a change
        self._job_state: dict[UUID, tuple[JobStatus, UUID | None, datetime | None]] = {}
        self._job_details: dict[UUID, tuple[object, ...]] = {}  # to spot an edit
        self._job_reports: dict[UUID, ServiceReport | None] = {}  # to spot a new slip
        self._company: Company | None = None
        self._service_types: dict[UUID, ServiceType] = {}
        self._payments: dict[UUID, Payment] = {}
        self._job_events: list[JobEvent] = []
        self._dispatch_runs: dict[UUID, DispatchRun] = {}
        self._run_updated_at: dict[UUID, datetime] = {}  # mirrors the updated_at column

    async def lock_writes(self) -> None:
        pass  # one caller at a time already

    async def commit(self) -> None:
        pass

    def _as_read(self, technician: Technician) -> Technician:
        # Same derivation as the Postgres row mapping: the slot count comes from the jobs,
        # and leave that was over before today is left out.
        technician.job_ids = [
            j.id for j in self._jobs.values() if j.technician_id == technician.id and j.is_open
        ]
        today, _ = day_bounds(local_day(datetime.now(UTC)))
        technician.leaves = [leave for leave in technician.leaves if leave.end > today]
        return technician

    async def add_technician(self, technician: Technician) -> Technician:
        self._technicians[technician.id] = technician
        return technician

    async def get_technician(
        self, technician_id: UUID, *, for_update: bool = False
    ) -> Technician | None:
        technician = self._technicians.get(technician_id)
        return self._as_read(technician) if technician else None

    async def list_technicians(
        self, limit: int | None = None, after: Keyset | None = None, *, for_update: bool = False
    ) -> list[Technician]:
        page = _page(self._technicians.values(), limit, after, by_created)
        return [self._as_read(t) for t in page]

    async def update_technician(self, technician: Technician) -> None:
        self._technicians[technician.id] = technician

    async def delete_technician(self, technician: Technician) -> None:
        del self._technicians[technician.id]
        if self._accounts is not None:
            self._accounts.close_technician(technician.id)

    async def add_leave(self, technician: Technician, leave: Leave) -> None:
        self._technicians[technician.id] = technician  # which carries it already

    async def delete_leave(self, leave: Leave) -> None:
        for technician in self._technicians.values():
            technician.leaves = [kept for kept in technician.leaves if kept.id != leave.id]

    async def add_customer(self, customer: Customer) -> Customer:
        self._customers[customer.id] = customer
        return customer

    async def get_customer(self, customer_id: UUID, *, for_update: bool = False) -> Customer | None:
        return self._customers.get(customer_id)

    async def list_customers(
        self, limit: int | None = None, after: tuple[str, UUID] | None = None, q: str = ""
    ) -> list[Customer]:
        search = Search.parse(q)
        return _page(
            [c for c in self._customers.values() if search.finds(c)],
            limit,
            (_alphabetical(after[0]), after[1]) if after else None,
            lambda c: (_alphabetical(c.name), c.id),
        )

    async def tally_customers(self, customer_ids: Sequence[UUID]) -> dict[UUID, CustomerTally]:
        tallies = {}
        for customer_id in customer_ids:
            jobs = [j for j in self._jobs.values() if j.customer_id == customer_id]
            tallies[customer_id] = CustomerTally(
                jobs=len(jobs),
                unfinished=sum(j.status in UNFINISHED_STATUSES for j in jobs),
                devices=sum(d.customer_id == customer_id for d in self._devices.values()),
            )
        return tallies

    async def update_customer(self, customer: Customer) -> None:
        self._customers[customer.id] = customer

    async def delete_customer(self, customer: Customer) -> None:
        del self._customers[customer.id]
        self._devices = {k: d for k, d in self._devices.items() if d.customer_id != customer.id}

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
        return _page(mine, limit, after, by_created)

    async def update_device(self, device: Device) -> None:
        self._devices[device.id] = device

    async def delete_device(self, device: Device) -> None:
        del self._devices[device.id]

    async def list_due_devices(
        self, by: date, limit: int | None = None, after: tuple[date, UUID] | None = None
    ) -> list[tuple[Device, Customer]]:
        due = [d for d in self._devices.values() if d.next_due_on and d.next_due_on <= by]
        page = _page(due, limit, after, lambda d: (d.next_due_on, d.id))
        return [(d, self._customers[d.customer_id]) for d in page]

    async def list_unfinished_jobs_for_devices(self, device_ids: Sequence[UUID]) -> list[Job]:
        wanted = set(device_ids)
        return [
            j
            for j in self._jobs.values()
            if j.device_id in wanted and j.status in UNFINISHED_STATUSES
        ]

    async def add_service_type(self, service: ServiceType) -> ServiceType:
        self._service_types[service.id] = service
        return service

    async def get_service_type(self, service_type_id: UUID) -> ServiceType | None:
        return self._service_types.get(service_type_id)

    async def list_service_types(
        self, limit: int | None = None, after: tuple[str, UUID] | None = None
    ) -> list[ServiceType]:
        return _page(
            self._service_types.values(),
            limit,
            (_alphabetical(after[0]), after[1]) if after else None,
            lambda s: (_alphabetical(s.name), s.id),
        )

    async def update_service_type(self, service: ServiceType) -> None:
        self._service_types[service.id] = service

    async def delete_service_type(self, service: ServiceType) -> None:
        del self._service_types[service.id]

    async def list_skills(self) -> list[str]:
        ranked = [(1, s) for t in self._technicians.values() for s in t.skills]
        ranked += [(2, s.skill) for s in self._service_types.values()]
        ranked += [(3, d.skill) for d in self._devices.values()]
        ranked += [(3, j.skill) for j in self._jobs.values() if j.status in UNFINISHED_STATUSES]
        return list(dict.fromkeys(skill for _, skill in sorted(ranked)))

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
        *,
        status: Collection[JobStatus] | None = None,
        technician_id: UUID | None = None,
        customer_id: UUID | None = None,
        span: Span = EVER,
        latest: bool = False,
    ) -> list[Job]:
        jobs = [
            j
            for j in self._jobs.values()
            if (status is None or j.status in status)
            and (technician_id is None or j.technician_id == technician_id)
            and (customer_id is None or j.customer_id == customer_id)
            and _within(span, j)
            and (not unpaid or _owes(j))
        ]
        if day is not None:
            jobs = [
                j
                for j in jobs
                if j.status is JobStatus.PENDING
                or (j.scheduled_start is not None and day[0] <= j.scheduled_start < day[1])
            ]
        position = (lambda j: (j.when, j.id)) if unpaid or latest else by_created
        return _page(jobs, limit, after, position, descending=latest)

    async def job_report(self, days: int | None, today: date) -> JobReport:
        jobs = await self.list_jobs()
        latest = max((local_day(j.when) for j in jobs), default=None)
        span = last_days(days, latest, today) if days else EVER
        jobs = [j for j in jobs if _within(span, j)]

        def of(key: Callable[[Job], object]) -> dict[Any, list[Job]]:
            groups: dict[Any, list[Job]] = {}
            for job in jobs:
                if (k := key(job)) is not None:
                    groups.setdefault(k, []).append(job)
            return groups

        by_technician = {t.id: list[Job]() for t in self._technicians.values()}
        by_technician |= of(lambda j: j.technician_id)
        names = {t.id: t.name for t in self._technicians.values()}
        technicians = [_line(str(i), names.get(i), mine) for i, mine in by_technician.items()]
        typed = of(lambda j: j.customer_id or (j.customer_name or None))
        customers = [
            _line(
                str(who) if isinstance(who, UUID) else f"name:{who}",
                next((j.customer_name for j in reversed(theirs) if j.customer_name), None),
                theirs,
            )
            for who, theirs in typed.items()
        ]
        skills = [_line(skill, skill, theirs) for skill, theirs in of(lambda j: j.skill).items()]
        return JobReport(
            span=span,
            totals=ReportTotals.of(Counter((j.status, j.outcome) for j in jobs)),
            technicians=sorted(
                technicians,
                key=lambda x: (-x.completed, x.name is None, _alphabetical(x.name or ""), x.key),
            ),
            skills=sorted(skills, key=lambda x: (-x.jobs, _alphabetical(x.key))),
            customers=sorted(
                customers, key=lambda x: (-x.jobs, _alphabetical(x.name or ""), x.key)
            )[:BUSIEST_CUSTOMERS],
        )

    async def list_report_rows(self, span: Span) -> list[ReportRow]:
        names = {t.id: t.name for t in self._technicians.values()}
        return [
            ReportRow(
                day=local_day(j.when),
                title=j.title,
                skill=j.skill,
                priority=j.priority,
                status=j.status,
                outcome=j.outcome,
                technician=names.get(j.technician_id) if j.technician_id else None,
                customer_name=j.customer_name,
                customer_phone=j.customer_phone,
                address=j.address,
                duration_min=j.duration_min,
            )
            for j in sorted(await self.list_jobs(span=span), key=lambda j: (j.when, j.id))
        ]

    async def list_open_jobs(self) -> list[Job]:
        return [j for j in self._jobs.values() if j.is_open]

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
        mine = [p for p in self._payments.values() if p.job_id == job_id]
        return _page(mine, None, None, by_created)

    async def list_payments(
        self,
        since: date,
        limit: int | None = None,
        after: tuple[date, datetime, UUID] | None = None,
    ) -> list[Payment]:
        return _page(
            [p for p in self._payments.values() if p.received_on >= since],
            limit,
            after,
            lambda p: (p.received_on, p.created_at, p.id),
            descending=True,
        )

    async def money_summary(self, since: date) -> MoneySummary:
        owing = [j.balance_kurus for j in self._jobs.values() if _owes(j)]
        collected = dict.fromkeys(PaymentMethod, 0)
        for payment in await self.list_payments(since):
            collected[payment.method] += payment.amount_kurus
        return MoneySummary(sum(owing), len(owing), collected)

    async def delete_payment(self, job: Job, payment: Payment) -> None:
        del self._payments[payment.id]
        self._payment_event(job, payment, JobEventKind.PAYMENT_REMOVED)

    def _payment_event(self, job: Job, payment: Payment, kind: JobEventKind) -> None:
        self._add_remark(job, kind, f"{payment.method.value} {payment.amount_kurus}")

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
        return self._add_remark(job, JobEventKind.NOTE_ADDED, text)

    async def add_message_opened(self, job: Job, kind: MessageKind) -> JobEvent:
        return self._add_remark(job, JobEventKind.MESSAGE_OPENED, kind.value)

    def _add_remark(self, job: Job, kind: JobEventKind, note: str) -> JobEvent:
        event = JobEvent(
            job_id=job.id,
            kind=kind,
            from_status=job.status,
            to_status=job.status,
            technician_id=job.technician_id,
            from_technician_id=job.technician_id,
            scheduled_start=job.scheduled_start,
            note=note,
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
