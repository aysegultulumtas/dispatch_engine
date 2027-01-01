"""Repository contract. InMemoryRepository and PostgresRepository both implement this,
so routes can depend on the shape without caring which backend is behind it.

Unit of work: add_*/update_* stage changes; nothing is durable until commit().
A use case that reads with for_update=True holds those rows until it commits, so
two requests can never both decide on the same technician's free time. Lock
order is always customers, then technicians, then jobs, which rules out deadlocks between
requests and the batch worker. PostgresRepository also queues every writing
transaction behind one lock taken before those (see its lock_writes), so the
live feed's seq order is commit order.
"""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol
from uuid import UUID

from dispatch_engine.domain import (
    Company,
    Customer,
    CustomerTally,
    Device,
    DispatchRun,
    DispatchRunStatus,
    Job,
    JobEvent,
    JobReport,
    JobStatus,
    Leave,
    MessageKind,
    MoneySummary,
    Payment,
    ReportRow,
    ServiceType,
    Span,
    Technician,
)

# Keyset cursor position: list_* return rows ordered by (created_at, id), unless
# they say otherwise, and `after` resumes strictly past this pair. limit=None means
# everything (the worker needs every pending job, not a page).
Keyset = tuple[datetime, UUID]


class _Stored(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def created_at(self) -> datetime: ...


def by_created(item: _Stored) -> Keyset:
    """Where an item stands in that order."""
    return item.created_at, item.id


EVER = Span()

# Letters a search takes as the same, so "sisli" finds "Şişli" and "KAZIM" finds
# "Kâzım". Capitals are listed too: what lower() makes of I and İ depends on the locale.
ACCENTED = "ÇĞİIÖŞÜÂÎÛçğıöşüâîû"
PLAIN = "cgiiosuaiucgiosuaiu"
_FOLD = str.maketrans(ACCENTED, PLAIN)


@dataclass(frozen=True)
class Search:
    """What somebody typed to find a customer: the beginnings of words in the name or
    address, in any order, or part of a phone number however either is written. Only
    beginnings: "kaya" is a family, not everybody who lives in Çankaya."""

    words: tuple[str, ...]  # letters and digits only; none finds everybody
    digits: tuple[str, ...]  # the number as typed, and without the country code

    @classmethod
    def parse(cls, typed: str) -> "Search":
        number = re.sub(r"[^0-9]", "", typed).lstrip("0")
        spelled = {number, number.removeprefix("90")}
        if any(c.isalpha() for c in typed):
            spelled = set()
        # Fewer than three digits are in too many numbers to mean one.
        digits = tuple(sorted(d for d in spelled if len(d) >= 3))
        return cls(tuple(re.findall(r"[^\W_]+", typed.translate(_FOLD).lower())), digits)

    def finds(self, customer: Customer) -> bool:
        text = f"{customer.name} {customer.address or ''}".translate(_FOLD).lower()
        phone = re.sub(r"[^0-9]", "", customer.phone or "")
        return all(re.search(rf"\b{word}", text) for word in self.words) or any(
            digits in phone for digits in self.digits
        )


class Repository(Protocol):
    async def commit(self) -> None: ...
    # Queue this unit of work behind every other writer until commit, for a use
    # case that must read a whole list before it adds to it.
    async def lock_writes(self) -> None: ...

    async def add_technician(self, technician: Technician) -> Technician: ...
    async def get_technician(
        self, technician_id: UUID, *, for_update: bool = False
    ) -> Technician | None: ...
    async def list_technicians(
        self, limit: int | None = None, after: Keyset | None = None, *, for_update: bool = False
    ) -> list[Technician]: ...
    async def update_technician(self, technician: Technician) -> None: ...
    # Soft delete: hidden from every read from here on, the row and history stay.
    # Their sign-in is closed in the same unit of work.
    async def delete_technician(self, technician: Technician) -> None: ...
    # A technician is read with their leave, but not with what was over before today.
    async def add_leave(self, technician: Technician, leave: Leave) -> None: ...
    async def delete_leave(self, leave: Leave) -> None: ...  # soft

    async def add_customer(self, customer: Customer) -> Customer: ...
    async def get_customer(
        self, customer_id: UUID, *, for_update: bool = False
    ) -> Customer | None: ...
    # By name, in Turkish alphabetical order; `q` narrows it (see Search).
    async def list_customers(
        self, limit: int | None = None, after: tuple[str, UUID] | None = None, q: str = ""
    ) -> list[Customer]: ...
    async def tally_customers(self, customer_ids: Sequence[UUID]) -> dict[UUID, CustomerTally]: ...
    async def update_customer(self, customer: Customer) -> None: ...
    async def delete_customer(self, customer: Customer) -> None: ...  # soft, devices too

    # Customers' appliances; soft delete, like customers.
    async def add_device(self, device: Device) -> Device: ...
    async def get_device(self, device_id: UUID, *, for_update: bool = False) -> Device | None: ...
    async def list_devices(
        self,
        limit: int | None = None,
        after: Keyset | None = None,
        customer_id: UUID | None = None,
    ) -> list[Device]: ...
    async def update_device(self, device: Device) -> None: ...
    async def delete_device(self, device: Device) -> None: ...
    # Due for maintenance on or before `by`, longest overdue first, with the customer.
    async def list_due_devices(
        self, by: date, limit: int | None = None, after: tuple[date, UUID] | None = None
    ) -> list[tuple[Device, Customer]]: ...
    async def list_unfinished_jobs_for_devices(self, device_ids: Sequence[UUID]) -> list[Job]: ...

    # What the firm sells by name, in Turkish alphabetical order; soft delete.
    async def add_service_type(self, service: ServiceType) -> ServiceType: ...
    async def get_service_type(self, service_type_id: UUID) -> ServiceType | None: ...
    async def list_service_types(
        self, limit: int | None = None, after: tuple[str, UUID] | None = None
    ) -> list[ServiceType]: ...
    async def update_service_type(self, service: ServiceType) -> None: ...
    async def delete_service_type(self, service: ServiceType) -> None: ...

    # Every skill as it is written somewhere that still counts: the team's first (what
    # jobs are matched on), then the service types', then devices and unfinished jobs.
    async def list_skills(self) -> list[str]: ...

    async def add_job(self, job: Job) -> Job: ...
    async def get_job(self, job_id: UUID, *, for_update: bool = False) -> Job | None: ...
    # Every filter given must hold. `day` keeps what a dispatcher's day view needs:
    # every pending job, plus every job scheduled within [start, end). `span` goes by
    # the day of Job.when. `unpaid` also orders by it: who has owed longest first.
    # `latest` turns that order round: the last visit first. With either, `after` is a
    # (when, id).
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
    ) -> list[Job]: ...
    async def get_jobs(self, job_ids: Sequence[UUID]) -> list[Job]: ...
    # A payment is written together with its job's new total and a history event.
    async def add_payment(self, job: Job, payment: Payment) -> None: ...
    async def get_payment(self, payment_id: UUID) -> Payment | None: ...
    async def list_job_payments(self, job_id: UUID) -> list[Payment]: ...
    # The latest money first: by the day it came in, then by when it was entered.
    async def list_payments(
        self,
        since: date,
        limit: int | None = None,
        after: tuple[date, datetime, UUID] | None = None,
    ) -> list[Payment]: ...
    # What is owed today, and what came in from `since` on.
    async def money_summary(self, since: date) -> MoneySummary: ...
    async def delete_payment(self, job: Job, payment: Payment) -> None: ...
    # The office's report over the last `days` days (None: ever), and a period's jobs
    # one by one for its spreadsheet.
    async def job_report(self, days: int | None, today: date) -> JobReport: ...
    async def list_report_rows(self, span: Span) -> list[ReportRow]: ...
    # Assigned / en route / on site: what blocks time on someone's schedule.
    async def list_open_jobs(self) -> list[Job]: ...
    async def update_job(self, job: Job) -> None: ...
    async def delete_job(self, job: Job) -> None: ...  # soft delete, audited
    # Audit trail: update_job records every status/schedule change with the repository's actor.
    async def list_job_events(self, job_id: UUID) -> list[JobEvent]: ...
    async def add_note(self, job: Job, text: str) -> JobEvent: ...
    async def add_message_opened(self, job: Job, kind: MessageKind) -> JobEvent: ...
    # Live feed: changes past a cursor in seq order, optionally only those that
    # concern one technician (now or before the change).
    async def list_job_events_after(
        self, seq: int, limit: int, technician_id: UUID | None = None
    ) -> list[JobEvent]: ...
    async def latest_job_event_seq(self) -> int: ...

    async def add_dispatch_run(self, run: DispatchRun) -> DispatchRun: ...
    async def list_dispatch_runs(self, limit: int) -> list[DispatchRun]: ...  # newest first
    async def get_dispatch_run(self, run_id: UUID) -> DispatchRun | None: ...
    async def update_dispatch_run(self, run: DispatchRun) -> None: ...

    # The installation's own details, one record; None until someone fills it in.
    async def get_company(self) -> Company | None: ...
    async def save_company(self, company: Company) -> None: ...

    # Maintenance (see worker/maintenance.py): runs unchanged since a cutoff, and
    # bulk removal of finished runs older than a cutoff.
    async def list_stale_dispatch_runs(
        self, status: DispatchRunStatus, not_updated_since: datetime
    ) -> list[DispatchRun]: ...
    async def delete_finished_dispatch_runs(self, before: datetime) -> int: ...
