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

from datetime import datetime
from typing import Protocol
from uuid import UUID

from dispatch_engine.domain import (
    Company,
    Customer,
    DispatchRun,
    DispatchRunStatus,
    Job,
    JobEvent,
    Technician,
)

# Keyset cursor position: list_* return rows ordered by (created_at, id) and
# `after` resumes strictly past this pair. limit=None means everything (the
# worker needs every pending job, not a page).
Keyset = tuple[datetime, UUID]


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
    async def delete_technician(self, technician: Technician) -> None: ...

    async def add_customer(self, customer: Customer) -> Customer: ...
    async def get_customer(
        self, customer_id: UUID, *, for_update: bool = False
    ) -> Customer | None: ...
    async def list_customers(
        self, limit: int | None = None, after: Keyset | None = None
    ) -> list[Customer]: ...
    async def update_customer(self, customer: Customer) -> None: ...
    async def delete_customer(self, customer: Customer) -> None: ...  # soft delete
    async def list_jobs_for_customer(self, customer_id: UUID) -> list[Job]: ...

    async def add_job(self, job: Job) -> Job: ...
    async def get_job(self, job_id: UUID, *, for_update: bool = False) -> Job | None: ...
    # `day` narrows the list to what a dispatcher's day view needs: every pending
    # job, plus every job scheduled within [start, end).
    async def list_jobs(
        self,
        limit: int | None = None,
        after: Keyset | None = None,
        day: tuple[datetime, datetime] | None = None,
    ) -> list[Job]: ...
    # Assigned / en route / on site: what blocks time on someone's schedule.
    async def list_open_jobs(self) -> list[Job]: ...
    async def list_jobs_for_technician(self, technician_id: UUID) -> list[Job]: ...
    async def update_job(self, job: Job) -> None: ...
    async def delete_job(self, job: Job) -> None: ...  # soft delete, audited
    # Audit trail: update_job records every status/schedule change with the repository's actor.
    async def list_job_events(self, job_id: UUID) -> list[JobEvent]: ...
    async def add_note(self, job: Job, text: str) -> JobEvent: ...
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
