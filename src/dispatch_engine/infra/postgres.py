"""PostgreSQL-backed repository. Converts between domain dataclasses and ORM rows;
domain objects never touch SQLAlchemy directly.

Every read uses populate_existing: a domain object is rebuilt from what the
database holds now, never from a row cached earlier in the same session (the SSE
stream polls on one long-lived session; the worker re-reads after locking).
"""

from collections.abc import Collection, Sequence
from datetime import UTC, date, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    Select,
    String,
    and_,
    case,
    delete,
    func,
    literal,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import aggregate_order_by, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import SessionTransaction, selectinload

from dispatch_engine.domain import (
    BUSIEST_CUSTOMERS,
    OPEN_STATUSES,
    UNFINISHED_STATUSES,
    Assignment,
    Company,
    Customer,
    CustomerTally,
    Device,
    DispatchRun,
    DispatchRunStatus,
    GeoPoint,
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
    Priority,
    ReportLine,
    ReportRow,
    ReportTotals,
    RunReport,
    ServiceReport,
    ServiceType,
    Span,
    Technician,
    TimeWindow,
    Unplaced,
    UnplacedReason,
    VisitOutcome,
    day_bounds,
    last_days,
    local_day,
)

from .orm import (
    AccountRow,
    CompanyRow,
    CustomerRow,
    DeviceRow,
    DispatchRunRow,
    JobEventRow,
    JobRow,
    LeaveRow,
    PaymentRow,
    ServiceTypeRow,
    TechnicianRow,
)
from .repository import ACCENTED, EVER, PLAIN, Keyset, Search

_FINISHED = (DispatchRunStatus.SUCCEEDED.value, DispatchRunStatus.FAILED.value)
_OPEN = [s.value for s in OPEN_STATUSES]
_UNFINISHED = [s.value for s in UNFINISHED_STATUSES]
_FRESH = {"populate_existing": True}
_TURKISH = "tr-x-icu"  # the collation that puts Ç after C and İ after I
# The moment a job is about: the rule of Job.when.
_WHEN = func.coalesce(JobRow.scheduled_start, JobRow.window_start, JobRow.created_at)
# The rule of Job.is_done.
_DONE = and_(JobRow.status == JobStatus.COMPLETED.value, JobRow.outcome.is_(None))
# The rule of Job.balance_kurus, visits only.
_OWED = and_(
    JobRow.status.in_([JobStatus.ON_SITE.value, JobStatus.COMPLETED.value]),
    JobRow.fee_kurus > JobRow.paid_kurus,
)
# Arbitrary key for PostgresRepository.lock_writes; no other advisory lock exists here.
_WRITE_LOCK = 7_310_001


def _technician_to_domain(row: TechnicianRow) -> Technician:
    return Technician(
        id=row.id,
        name=row.name,
        max_jobs=row.max_jobs,
        skills=frozenset(row.skills),
        home=GeoPoint(row.home_lat, row.home_lng)
        if row.home_lat is not None and row.home_lng is not None
        else None,
        shift_start=row.shift_start,
        shift_end=row.shift_end,
        break_start=row.break_start,
        break_end=row.break_end,
        days_off=frozenset(row.days_off),
        leaves=[Leave(leave.starts_at, leave.ends_at, id=leave.id) for leave in row.leaves],
        active=row.active,
        job_ids=[j.id for j in row.jobs],  # the open ones: see _technicians
        created_at=row.created_at,
    )


def _customer_to_domain(row: CustomerRow) -> Customer:
    return Customer(
        id=row.id,
        name=row.name,
        phone=row.phone,
        address=row.address,
        location=GeoPoint(row.lat, row.lng)
        if row.lat is not None and row.lng is not None
        else None,
        notes=row.notes,
        created_at=row.created_at,
    )


def _write_customer(row: CustomerRow, customer: Customer) -> None:
    row.name = customer.name
    row.phone = customer.phone
    row.address = customer.address
    row.lat = customer.location.lat if customer.location else None
    row.lng = customer.location.lng if customer.location else None
    row.notes = customer.notes


def _device_to_domain(row: DeviceRow) -> Device:
    return Device(
        id=row.id,
        customer_id=row.customer_id,
        name=row.name,
        skill=row.skill,
        serial_number=row.serial_number,
        warranty_until=row.warranty_until,
        interval_months=row.interval_months,
        last_maintenance_on=row.last_maintenance_on,
        next_due_on=row.next_due_on,
        notes=row.notes,
        created_at=row.created_at,
    )


def _write_device(row: DeviceRow, device: Device) -> None:
    row.customer_id = device.customer_id
    row.name = device.name
    row.skill = device.skill
    row.serial_number = device.serial_number
    row.warranty_until = device.warranty_until
    row.interval_months = device.interval_months
    row.last_maintenance_on = device.last_maintenance_on
    row.next_due_on = device.next_due_on
    row.notes = device.notes


def _service_type_to_domain(row: ServiceTypeRow) -> ServiceType:
    return ServiceType(
        id=row.id,
        name=row.name,
        skill=row.skill,
        duration_min=row.duration_min,
        fee_kurus=row.fee_kurus,
        created_at=row.created_at,
    )


def _write_service_type(row: ServiceTypeRow, service: ServiceType) -> None:
    row.name = service.name
    row.skill = service.skill
    row.duration_min = service.duration_min
    row.fee_kurus = service.fee_kurus


def _outcome(stored: str | None) -> VisitOutcome | None:
    return VisitOutcome(stored) if stored else None


def _job_to_domain(row: JobRow) -> Job:
    return Job(
        id=row.id,
        title=row.title,
        skill=row.skill,
        priority=Priority(row.priority),
        duration_min=row.duration_min,
        window=TimeWindow(row.window_start, row.window_end)
        if row.window_start is not None and row.window_end is not None
        else None,
        location=GeoPoint(row.lat, row.lng)
        if row.lat is not None and row.lng is not None
        else None,
        address=row.address,
        customer_id=row.customer_id,
        customer_name=row.customer_name,
        customer_phone=row.customer_phone,
        notes=row.notes,
        device_id=row.device_id,
        device_label=row.device_label,
        maintenance=row.maintenance,
        quoted_fee_kurus=row.quoted_fee_kurus,
        awaiting_parts=row.awaiting_parts,
        follows_job_id=row.follows_job_id,
        follows_outcome=_outcome(row.follows_outcome),
        status=JobStatus(row.status),
        technician_id=row.technician_id,
        scheduled_start=row.scheduled_start,
        report=ServiceReport(
            work_done=row.work_done,
            device=row.device,
            under_warranty=row.under_warranty,
            fee_kurus=row.fee_kurus,
        )
        if row.work_done is not None
        else None,
        completed_at=row.completed_at,
        outcome=_outcome(row.outcome),
        paid_kurus=row.paid_kurus,
        created_at=row.created_at,
    )


def _payment_to_domain(row: PaymentRow) -> Payment:
    return Payment(
        id=row.id,
        job_id=row.job_id,
        amount_kurus=row.amount_kurus,
        method=PaymentMethod(row.method),
        received_on=row.received_on,
        note=row.note,
        recorded_by=row.recorded_by,
        created_at=row.created_at,
    )


def _write_job(row: JobRow, job: Job) -> None:
    row.title = job.title
    row.skill = job.skill
    row.status = job.status.value
    row.priority = job.priority.value
    row.duration_min = job.duration_min
    row.window_start = job.window.start if job.window else None
    row.window_end = job.window.end if job.window else None
    row.lat = job.location.lat if job.location else None
    row.lng = job.location.lng if job.location else None
    row.address = job.address
    row.customer_id = job.customer_id
    row.customer_name = job.customer_name
    row.customer_phone = job.customer_phone
    row.notes = job.notes
    row.device_id = job.device_id
    row.device_label = job.device_label
    row.maintenance = job.maintenance
    row.quoted_fee_kurus = job.quoted_fee_kurus
    row.awaiting_parts = job.awaiting_parts
    row.follows_job_id = job.follows_job_id
    row.follows_outcome = job.follows_outcome.value if job.follows_outcome else None
    row.technician_id = job.technician_id
    row.scheduled_start = job.scheduled_start
    row.work_done = job.report.work_done if job.report else None
    row.device = job.report.device if job.report else None
    row.under_warranty = job.report.under_warranty if job.report else False
    row.fee_kurus = job.report.fee_kurus if job.report else None
    row.completed_at = job.completed_at
    row.outcome = job.outcome.value if job.outcome else None
    row.paid_kurus = job.paid_kurus


def _write_technician(row: TechnicianRow, technician: Technician) -> None:
    row.name = technician.name
    row.max_jobs = technician.max_jobs
    row.skills = sorted(technician.skills)
    row.home_lat = technician.home.lat if technician.home else None
    row.home_lng = technician.home.lng if technician.home else None
    row.shift_start = technician.shift_start
    row.shift_end = technician.shift_end
    row.break_start = technician.break_start
    row.break_end = technician.break_end
    row.days_off = sorted(technician.days_off)
    row.active = technician.active


def _assignment_to_json(a: Assignment) -> dict[str, Any]:
    return {
        "job_id": str(a.job_id),
        "technician_id": str(a.technician_id),
        "scheduled_start": a.scheduled_start.isoformat() if a.scheduled_start else "",
        "travel_minutes": a.travel_minutes,
        "distance_km": a.distance_km,
        "previous_job_id": str(a.previous_job_id) if a.previous_job_id else None,
    }


def _assignment_from_json(a: dict[str, Any]) -> Assignment:
    # .get(): runs recorded before scheduling or before legs lack the newer keys.
    return Assignment(
        job_id=UUID(a["job_id"]),
        technician_id=UUID(a["technician_id"]),
        scheduled_start=datetime.fromisoformat(a["scheduled_start"])
        if a.get("scheduled_start")
        else None,
        travel_minutes=a.get("travel_minutes", 0),
        distance_km=a.get("distance_km", 0.0),
        previous_job_id=UUID(a["previous_job_id"]) if a.get("previous_job_id") else None,
    )


def _report_to_json(r: RunReport) -> dict[str, Any]:
    return {
        "considered": r.considered,
        "drive_minutes": r.drive_minutes,
        "drive_km": r.drive_km,
        "baseline_placed": r.baseline_placed,
        "baseline_drive_minutes": r.baseline_drive_minutes,
        "baseline_drive_km": r.baseline_drive_km,
        "unplaced": [
            {
                "job_id": str(u.job_id),
                "reason": u.reason.value,
                "detail": u.detail,
                "blocking_job_ids": [str(b) for b in u.blocking_job_ids],
            }
            for u in r.unplaced
        ],
    }


def _report_from_json(r: dict[str, Any]) -> RunReport:
    return RunReport(
        considered=r["considered"],
        drive_minutes=r["drive_minutes"],
        drive_km=r["drive_km"],
        baseline_placed=r["baseline_placed"],
        baseline_drive_minutes=r["baseline_drive_minutes"],
        baseline_drive_km=r["baseline_drive_km"],
        unplaced=[
            Unplaced(
                job_id=UUID(u["job_id"]),
                reason=UnplacedReason(u["reason"]),
                detail=u["detail"],
                blocking_job_ids=tuple(UUID(b) for b in u["blocking_job_ids"]),
            )
            for u in r["unplaced"]
        ],
    )


def _dispatch_run_to_domain(row: DispatchRunRow) -> DispatchRun:
    return DispatchRun(
        id=row.id,
        status=DispatchRunStatus(row.status),
        assignments=[_assignment_from_json(a) for a in row.assignments],
        report=_report_from_json(row.report) if row.report else None,
        error=row.error,
        created_at=row.created_at,
    )


def _job_event_to_domain(row: JobEventRow) -> JobEvent:
    return JobEvent(
        id=row.id,
        job_id=row.job_id,
        kind=JobEventKind(row.kind),
        from_status=JobStatus(row.from_status),
        to_status=JobStatus(row.to_status),
        technician_id=row.technician_id,
        from_technician_id=row.from_technician_id,
        scheduled_start=row.scheduled_start,
        note=row.note,
        actor=row.actor,
        seq=row.seq,
        created_at=row.created_at,
    )


def _technicians() -> Select[tuple[TechnicianRow]]:
    # selectinload: the open-job count needs the jobs, and lazy loading would
    # raise MissingGreenlet under asyncio. Only the open ones: every booking and
    # every screen reads the team, and a technician's past only grows.
    held = selectinload(TechnicianRow.jobs.and_(JobRow.status.in_(_OPEN)))
    today, _ = day_bounds(local_day(datetime.now(UTC)))
    away = selectinload(
        TechnicianRow.leaves.and_(LeaveRow.deleted_at.is_(None), LeaveRow.ends_at > today)
    )
    return select(TechnicianRow).options(held, away).where(TechnicianRow.deleted_at.is_(None))


def _customers() -> Select[tuple[CustomerRow]]:
    return select(CustomerRow).where(CustomerRow.deleted_at.is_(None))


def _devices() -> Select[tuple[DeviceRow]]:
    return select(DeviceRow).where(DeviceRow.deleted_at.is_(None))


def _service_types() -> Select[tuple[ServiceTypeRow]]:
    return select(ServiceTypeRow).where(ServiceTypeRow.deleted_at.is_(None))


def _jobs() -> Select[tuple[JobRow]]:
    return select(JobRow).where(JobRow.deleted_at.is_(None))


def _payments() -> Select[tuple[PaymentRow]]:
    return select(PaymentRow).where(PaymentRow.deleted_at.is_(None))


def _within(span: Span) -> list[ColumnElement[bool]]:
    bounds = []
    if span.first is not None:
        bounds.append(_WHEN >= day_bounds(span.first)[0])
    if span.last is not None:
        bounds.append(_WHEN < day_bounds(span.last)[1])
    return bounds


def _found_by(search: Search) -> ColumnElement[bool]:
    """Search.finds, as SQL."""
    text = func.concat_ws(" ", CustomerRow.name, CustomerRow.address)
    text = func.lower(func.translate(text, ACCENTED, PLAIN))
    phone = func.regexp_replace(CustomerRow.phone, "[^0-9]", "", "g")
    return or_(
        and_(*(text.regexp_match(rf"\m{word}") for word in search.words)),
        *(phone.contains(digits) for digits in search.digits),
    )


class PostgresRepository:
    """One repository per request (or worker task), backed by one AsyncSession.
    `actor` is stamped on every job change it writes ("api", "worker:<run_id>")."""

    def __init__(self, session: AsyncSession, actor: str) -> None:
        self._session = session
        self._actor = actor
        self._write_locked: SessionTransaction | None = None

    async def commit(self) -> None:
        await self._session.commit()

    async def lock_writes(self) -> None:
        """Queue this transaction behind any other that changes jobs or technicians,
        until it commits or rolls back.

        job_events.seq is drawn when an event row is inserted, not when its
        transaction commits. With two writers in flight the later seq could commit
        first, and a live feed that moved its cursor past it would never see the
        earlier one. One writer at a time makes seq order commit order.

        Every for_update read and every write below takes it first, before the
        transaction's first row lock, so a writer waiting here holds no row that
        the lock's holder needs: no deadlock. At real write contention the next
        step is reading behind pg_snapshot_xmin with an (xid8, seq) cursor."""
        transaction = self._session.sync_session.get_transaction()
        if transaction is not None and transaction is self._write_locked:
            return
        await self._session.execute(select(func.pg_advisory_xact_lock(_WRITE_LOCK)))
        self._write_locked = self._session.sync_session.get_transaction()

    async def add_technician(self, technician: Technician) -> Technician:
        await self.lock_writes()
        row = TechnicianRow(id=technician.id, created_at=technician.created_at)
        _write_technician(row, technician)
        self._session.add(row)
        await self._session.flush()
        return technician

    async def get_technician(
        self, technician_id: UUID, *, for_update: bool = False
    ) -> Technician | None:
        stmt = _technicians().where(TechnicianRow.id == technician_id)
        if for_update:
            await self.lock_writes()
            stmt = stmt.with_for_update(of=TechnicianRow)
        row = (await self._session.execute(stmt, execution_options=_FRESH)).scalar_one_or_none()
        return _technician_to_domain(row) if row else None

    async def list_technicians(
        self, limit: int | None = None, after: Keyset | None = None, *, for_update: bool = False
    ) -> list[Technician]:
        stmt = _technicians().order_by(TechnicianRow.created_at, TechnicianRow.id)
        if after is not None:
            stmt = stmt.where(tuple_(TechnicianRow.created_at, TechnicianRow.id) > after)
        if limit is not None:
            stmt = stmt.limit(limit)
        if for_update:
            await self.lock_writes()
            stmt = stmt.with_for_update(of=TechnicianRow)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_technician_to_domain(row) for row in rows]

    async def update_technician(self, technician: Technician) -> None:
        await self.lock_writes()
        row = await self._session.get(TechnicianRow, technician.id)
        if row is None:
            raise ValueError(f"technician {technician.id} not found")
        _write_technician(row, technician)

    async def delete_technician(self, technician: Technician) -> None:
        await self.lock_writes()
        row = await self._session.get(TechnicianRow, technician.id)
        if row is None:
            raise ValueError(f"technician {technician.id} not found")
        row.deleted_at = datetime.now(UTC)
        # Here, not in the account store: two transactions could leave somebody off
        # the roster who still signs in. Open sessions end too (see account_for).
        await self._session.execute(
            update(AccountRow).where(AccountRow.technician_id == technician.id).values(active=False)
        )

    async def add_leave(self, technician: Technician, leave: Leave) -> None:
        await self.lock_writes()
        self._session.add(
            LeaveRow(
                id=leave.id,
                technician_id=technician.id,
                starts_at=leave.start,
                ends_at=leave.end,
            )
        )
        await self._session.flush()

    async def delete_leave(self, leave: Leave) -> None:
        await self.lock_writes()
        row = await self._session.get(LeaveRow, leave.id)
        if row is None:
            raise ValueError(f"leave {leave.id} not found")
        row.deleted_at = datetime.now(UTC)

    async def add_customer(self, customer: Customer) -> Customer:
        await self.lock_writes()
        row = CustomerRow(id=customer.id, created_at=customer.created_at)
        _write_customer(row, customer)
        self._session.add(row)
        await self._session.flush()
        return customer

    async def get_customer(self, customer_id: UUID, *, for_update: bool = False) -> Customer | None:
        stmt = _customers().where(CustomerRow.id == customer_id)
        if for_update:
            await self.lock_writes()
            stmt = stmt.with_for_update()
        row = (await self._session.execute(stmt, execution_options=_FRESH)).scalar_one_or_none()
        return _customer_to_domain(row) if row else None

    async def list_customers(
        self, limit: int | None = None, after: tuple[str, UUID] | None = None, q: str = ""
    ) -> list[Customer]:
        name = CustomerRow.name.collate(_TURKISH)
        stmt = _customers().order_by(name, CustomerRow.id)
        if (search := Search.parse(q)).words:
            stmt = stmt.where(_found_by(search))
        if after is not None:
            stmt = stmt.where(tuple_(name, CustomerRow.id) > after)
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_customer_to_domain(row) for row in rows]

    async def tally_customers(self, customer_ids: Sequence[UUID]) -> dict[UUID, CustomerTally]:
        jobs = (
            select(
                JobRow.customer_id,
                func.count(),
                func.count().filter(JobRow.status.in_(_UNFINISHED)),
            )
            .where(JobRow.customer_id.in_(customer_ids), JobRow.deleted_at.is_(None))
            .group_by(JobRow.customer_id)
        )
        devices = (
            select(DeviceRow.customer_id, func.count())
            .where(DeviceRow.customer_id.in_(customer_ids), DeviceRow.deleted_at.is_(None))
            .group_by(DeviceRow.customer_id)
        )
        work = {i: (n, ahead) for i, n, ahead in (await self._session.execute(jobs)).tuples()}
        owned = dict((await self._session.execute(devices)).tuples().all())
        return {i: CustomerTally(*work.get(i, (0, 0)), owned.get(i, 0)) for i in customer_ids}

    async def update_customer(self, customer: Customer) -> None:
        await self.lock_writes()
        row = await self._session.get(CustomerRow, customer.id)
        if row is None:
            raise ValueError(f"customer {customer.id} not found")
        _write_customer(row, customer)

    async def delete_customer(self, customer: Customer) -> None:
        await self.lock_writes()
        row = await self._session.get(CustomerRow, customer.id)
        if row is None:
            raise ValueError(f"customer {customer.id} not found")
        row.deleted_at = datetime.now(UTC)
        await self._session.execute(
            update(DeviceRow)
            .where(DeviceRow.customer_id == customer.id, DeviceRow.deleted_at.is_(None))
            .values(deleted_at=row.deleted_at)
        )

    async def add_device(self, device: Device) -> Device:
        await self.lock_writes()
        row = DeviceRow(id=device.id, created_at=device.created_at)
        _write_device(row, device)
        self._session.add(row)
        await self._session.flush()
        return device

    async def get_device(self, device_id: UUID, *, for_update: bool = False) -> Device | None:
        stmt = _devices().where(DeviceRow.id == device_id)
        if for_update:
            await self.lock_writes()
            stmt = stmt.with_for_update()
        row = (await self._session.execute(stmt, execution_options=_FRESH)).scalar_one_or_none()
        return _device_to_domain(row) if row else None

    async def list_devices(
        self,
        limit: int | None = None,
        after: Keyset | None = None,
        customer_id: UUID | None = None,
    ) -> list[Device]:
        stmt = _devices().order_by(DeviceRow.created_at, DeviceRow.id)
        if customer_id is not None:
            stmt = stmt.where(DeviceRow.customer_id == customer_id)
        if after is not None:
            stmt = stmt.where(tuple_(DeviceRow.created_at, DeviceRow.id) > after)
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_device_to_domain(row) for row in rows]

    async def update_device(self, device: Device) -> None:
        await self.lock_writes()
        row = await self._session.get(DeviceRow, device.id)
        if row is None:
            raise ValueError(f"device {device.id} not found")
        _write_device(row, device)

    async def delete_device(self, device: Device) -> None:
        await self.lock_writes()
        row = await self._session.get(DeviceRow, device.id)
        if row is None:
            raise ValueError(f"device {device.id} not found")
        row.deleted_at = datetime.now(UTC)

    async def list_due_devices(
        self, by: date, limit: int | None = None, after: tuple[date, UUID] | None = None
    ) -> list[tuple[Device, Customer]]:
        stmt = (
            select(DeviceRow, CustomerRow)
            .join(CustomerRow, CustomerRow.id == DeviceRow.customer_id)
            .where(
                DeviceRow.deleted_at.is_(None),
                CustomerRow.deleted_at.is_(None),
                DeviceRow.next_due_on <= by,
            )
            .order_by(DeviceRow.next_due_on, DeviceRow.id)
            .limit(limit)
        )
        if after is not None:
            stmt = stmt.where(tuple_(DeviceRow.next_due_on, DeviceRow.id) > after)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).tuples().all()
        return [(_device_to_domain(d), _customer_to_domain(c)) for d, c in rows]

    async def list_unfinished_jobs_for_devices(self, device_ids: Sequence[UUID]) -> list[Job]:
        stmt = _jobs().where(JobRow.device_id.in_(device_ids), JobRow.status.in_(_UNFINISHED))
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_job_to_domain(row) for row in rows]

    async def add_service_type(self, service: ServiceType) -> ServiceType:
        await self.lock_writes()
        row = ServiceTypeRow(id=service.id, created_at=service.created_at)
        _write_service_type(row, service)
        self._session.add(row)
        await self._session.flush()
        return service

    async def get_service_type(self, service_type_id: UUID) -> ServiceType | None:
        stmt = _service_types().where(ServiceTypeRow.id == service_type_id)
        row = (await self._session.execute(stmt, execution_options=_FRESH)).scalar_one_or_none()
        return _service_type_to_domain(row) if row else None

    async def list_service_types(
        self, limit: int | None = None, after: tuple[str, UUID] | None = None
    ) -> list[ServiceType]:
        name = ServiceTypeRow.name.collate(_TURKISH)
        stmt = _service_types().order_by(name, ServiceTypeRow.id)
        if after is not None:
            stmt = stmt.where(tuple_(name, ServiceTypeRow.id) > after)
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_service_type_to_domain(row) for row in rows]

    async def update_service_type(self, service: ServiceType) -> None:
        await self.lock_writes()
        row = await self._session.get(ServiceTypeRow, service.id)
        if row is None:
            raise ValueError(f"service type {service.id} not found")
        _write_service_type(row, service)

    async def delete_service_type(self, service: ServiceType) -> None:
        await self.lock_writes()
        row = await self._session.get(ServiceTypeRow, service.id)
        if row is None:
            raise ValueError(f"service type {service.id} not found")
        row.deleted_at = datetime.now(UTC)

    async def list_skills(self) -> list[str]:
        held = func.unnest(TechnicianRow.skills).label("skill")
        written = union_all(
            select(held, literal(1).label("rank")).where(TechnicianRow.deleted_at.is_(None)),
            select(ServiceTypeRow.skill, literal(2)).where(ServiceTypeRow.deleted_at.is_(None)),
            select(DeviceRow.skill, literal(3)).where(DeviceRow.deleted_at.is_(None)),
            select(JobRow.skill, literal(3)).where(
                JobRow.deleted_at.is_(None), JobRow.status.in_(_UNFINISHED)
            ),
        ).subquery()
        skill = written.c.skill
        stmt = select(skill).group_by(skill)
        stmt = stmt.order_by(func.min(written.c.rank), skill.collate("C"))
        return list((await self._session.execute(stmt)).scalars())

    async def add_job(self, job: Job) -> Job:
        await self.lock_writes()
        row = JobRow(id=job.id, created_at=job.created_at)
        _write_job(row, job)
        self._session.add(row)
        await self._session.flush()  # the job row before the event that references it
        # An event like any other change, so the live feed announces new jobs too.
        self._session.add(
            JobEventRow(
                job_id=job.id,
                kind=JobEventKind.CREATED.value,
                from_status=job.status.value,
                to_status=job.status.value,
                technician_id=job.technician_id,
                scheduled_start=job.scheduled_start,
                actor=self._actor,
                created_at=datetime.now(UTC),
            )
        )
        await self._session.flush()
        return job

    async def get_job(self, job_id: UUID, *, for_update: bool = False) -> Job | None:
        stmt = _jobs().where(JobRow.id == job_id)
        if for_update:
            await self.lock_writes()
            stmt = stmt.with_for_update()
        row = (await self._session.execute(stmt, execution_options=_FRESH)).scalar_one_or_none()
        return _job_to_domain(row) if row else None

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
        position = tuple_(_WHEN if unpaid or latest else JobRow.created_at, JobRow.id)
        stmt = _jobs().where(*_within(span))
        stmt = stmt.order_by(*(p.desc() if latest else p for p in position))
        if unpaid:
            stmt = stmt.where(_OWED)
        if status is not None:
            stmt = stmt.where(JobRow.status.in_([s.value for s in status]))
        if technician_id is not None:
            stmt = stmt.where(JobRow.technician_id == technician_id)
        if customer_id is not None:
            stmt = stmt.where(JobRow.customer_id == customer_id)
        if day is not None:
            stmt = stmt.where(
                or_(
                    JobRow.status == JobStatus.PENDING.value,
                    and_(JobRow.scheduled_start >= day[0], JobRow.scheduled_start < day[1]),
                )
            )
        if after is not None:
            stmt = stmt.where(position < after if latest else position > after)
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_job_to_domain(row) for row in rows]

    async def job_report(self, days: int | None, today: date) -> JobReport:
        kept = JobRow.deleted_at.is_(None)
        span = EVER
        if days:
            latest = await self._session.scalar(select(func.max(_WHEN)).where(kept))
            span = last_days(days, local_day(latest) if latest else None, today)
        counted = [kept, *_within(span)]

        jobs, completed = func.count(JobRow.id), func.count(JobRow.id).filter(_DONE)
        numbers = (  # in ReportLine's order
            jobs,
            completed,
            func.count(JobRow.outcome),
            func.count(JobRow.id).filter(JobRow.status.in_(_UNFINISHED)),
            func.coalesce(func.sum(JobRow.duration_min).filter(_DONE), 0),
        )

        async def lines(stmt: Select[Any]) -> list[ReportLine]:
            return [ReportLine(*row) for row in (await self._session.execute(stmt)).all()]

        ended = (JobRow.status, JobRow.outcome)
        totals = select(*ended, jobs).where(*counted).group_by(*ended)
        # Outer: the idle are on the roster too. Whoever left is listed for the work done.
        listed = TechnicianRow.deleted_at.is_(None)
        technicians = (
            select(
                sql_cast(TechnicianRow.id, String),
                case((listed, TechnicianRow.name)),
                *numbers,
            )
            .outerjoin(JobRow, and_(JobRow.technician_id == TechnicianRow.id, *counted))
            .group_by(TechnicianRow.id)
            .having(or_(listed, jobs > 0))
            .order_by(
                completed.desc(),
                listed.desc(),
                TechnicianRow.name.collate(_TURKISH),
                TechnicianRow.id,
            )
        )
        skills = (
            select(JobRow.skill, JobRow.skill, *numbers)
            .where(*counted)
            .group_by(JobRow.skill)
            .order_by(jobs.desc(), JobRow.skill.collate(_TURKISH))
        )
        # By record, else by the name typed; under the name its newest job carries.
        named = JobRow.customer_name != ""
        who = func.coalesce(sql_cast(JobRow.customer_id, String), "name:" + JobRow.customer_name)
        newest = aggregate_order_by(
            JobRow.customer_name, JobRow.created_at.desc(), JobRow.id.desc()
        )
        name = func.array_agg(newest).filter(named)[1]
        customers = (
            select(who, name, *numbers)
            .where(*counted, or_(JobRow.customer_id.is_not(None), named))
            .group_by(who)
            .order_by(jobs.desc(), name.collate(_TURKISH), who)
            .limit(BUSIEST_CUSTOMERS)
        )
        found = (await self._session.execute(totals)).tuples()
        return JobReport(
            span=span,
            totals=ReportTotals.of({(JobStatus(s), _outcome(o)): n for s, o, n in found}),
            technicians=await lines(technicians),
            skills=await lines(skills),
            customers=await lines(customers),
        )

    async def list_report_rows(self, span: Span) -> list[ReportRow]:
        # Columns, not JobRow objects: "everything" is tens of thousands of jobs.
        stmt = (
            select(
                _WHEN,
                JobRow.title,
                JobRow.skill,
                JobRow.priority,
                JobRow.status,
                JobRow.outcome,
                TechnicianRow.name,
                JobRow.customer_name,
                JobRow.customer_phone,
                JobRow.address,
                JobRow.duration_min,
            )
            .outerjoin(
                TechnicianRow,
                and_(TechnicianRow.id == JobRow.technician_id, TechnicianRow.deleted_at.is_(None)),
            )
            .where(JobRow.deleted_at.is_(None), *_within(span))
            .order_by(_WHEN, JobRow.id)
        )
        found = await self._session.execute(stmt)
        return [
            ReportRow(
                local_day(when),
                title,
                skill,
                Priority(priority),
                JobStatus(status),
                _outcome(outcome),
                *rest,
            )
            for when, title, skill, priority, status, outcome, *rest in found
        ]

    async def list_open_jobs(self) -> list[Job]:
        stmt = _jobs().where(JobRow.status.in_(_OPEN))
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_job_to_domain(row) for row in rows]

    async def update_job(self, job: Job) -> None:
        await self.lock_writes()
        row = await self._session.get(JobRow, job.id)
        if row is None:
            raise ValueError(f"job {job.id} not found")
        kind: JobEventKind | None = None
        stored = _job_to_domain(row)
        if row.status != job.status.value:
            kind = JobEventKind.STATUS_CHANGED
        elif (row.technician_id, row.scheduled_start) != (job.technician_id, job.scheduled_start):
            kind = JobEventKind.RESCHEDULED
        elif stored.report != job.report:
            kind = JobEventKind.REPORTED
        elif stored.details() != job.details():
            kind = JobEventKind.EDITED
        if kind is not None:
            # Same transaction as the update: the audit row and the change land together.
            self._session.add(
                JobEventRow(
                    job_id=job.id,
                    kind=kind.value,
                    from_status=row.status,
                    to_status=job.status.value,
                    technician_id=job.technician_id,
                    from_technician_id=row.technician_id,
                    scheduled_start=job.scheduled_start,
                    actor=self._actor,
                    # Not the column default: now() is the transaction start, so every
                    # event of one unit of work would share a timestamp and lose order.
                    created_at=datetime.now(UTC),
                )
            )
        _write_job(row, job)

    async def get_jobs(self, job_ids: Sequence[UUID]) -> list[Job]:
        stmt = _jobs().where(JobRow.id.in_(job_ids))
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_job_to_domain(row) for row in rows]

    async def add_payment(self, job: Job, payment: Payment) -> None:
        await self.update_job(job)  # the new total; takes the write lock first
        row = PaymentRow(
            id=payment.id,
            job_id=job.id,
            amount_kurus=payment.amount_kurus,
            method=payment.method.value,
            received_on=payment.received_on,
            note=payment.note,
            recorded_by=payment.recorded_by,
            created_at=payment.created_at,
        )
        self._session.add(row)
        await self._payment_event(job, payment, JobEventKind.PAID)

    async def get_payment(self, payment_id: UUID) -> Payment | None:
        stmt = _payments().where(PaymentRow.id == payment_id)
        row = (await self._session.execute(stmt, execution_options=_FRESH)).scalar_one_or_none()
        return _payment_to_domain(row) if row else None

    async def list_job_payments(self, job_id: UUID) -> list[Payment]:
        stmt = _payments().where(PaymentRow.job_id == job_id)
        stmt = stmt.order_by(PaymentRow.created_at, PaymentRow.id)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_payment_to_domain(row) for row in rows]

    async def list_payments(
        self,
        since: date,
        limit: int | None = None,
        after: tuple[date, datetime, UUID] | None = None,
    ) -> list[Payment]:
        position = (PaymentRow.received_on, PaymentRow.created_at, PaymentRow.id)
        stmt = _payments().where(PaymentRow.received_on >= since)
        stmt = stmt.order_by(*(column.desc() for column in position))
        if after is not None:
            stmt = stmt.where(tuple_(*position) < after)
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_payment_to_domain(row) for row in rows]

    async def money_summary(self, since: date) -> MoneySummary:
        owed = select(func.count(), func.sum(JobRow.fee_kurus - JobRow.paid_kurus)).where(
            JobRow.deleted_at.is_(None), _OWED
        )
        owed_jobs, owed_kurus = (await self._session.execute(owed)).one()
        by_method = (
            select(PaymentRow.method, func.sum(PaymentRow.amount_kurus))
            .where(PaymentRow.deleted_at.is_(None), PaymentRow.received_on >= since)
            .group_by(PaymentRow.method)
        )
        received = dict((await self._session.execute(by_method)).tuples().all())
        return MoneySummary(
            owed_kurus=owed_kurus or 0,
            owed_jobs=owed_jobs,
            collected={method: received.get(method.value, 0) for method in PaymentMethod},
        )

    async def delete_payment(self, job: Job, payment: Payment) -> None:
        await self.update_job(job)
        row = await self._session.get(PaymentRow, payment.id)
        if row is None:
            raise ValueError(f"payment {payment.id} not found")
        row.deleted_at = datetime.now(UTC)
        await self._payment_event(job, payment, JobEventKind.PAYMENT_REMOVED)

    async def _payment_event(self, job: Job, payment: Payment, kind: JobEventKind) -> None:
        await self._add_remark(job, kind, f"{payment.method.value} {payment.amount_kurus}")

    async def delete_job(self, job: Job) -> None:
        await self.lock_writes()
        row = await self._session.get(JobRow, job.id)
        if row is None:
            raise ValueError(f"job {job.id} not found")
        row.deleted_at = datetime.now(UTC)
        self._session.add(
            JobEventRow(
                job_id=job.id,
                kind=JobEventKind.DELETED.value,
                from_status=row.status,
                to_status=row.status,
                technician_id=row.technician_id,
                from_technician_id=row.technician_id,
                actor=self._actor,
                created_at=datetime.now(UTC),
            )
        )

    async def list_job_events(self, job_id: UUID) -> list[JobEvent]:
        stmt = select(JobEventRow).where(JobEventRow.job_id == job_id).order_by(JobEventRow.seq)
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_job_event_to_domain(row) for row in rows]

    async def add_note(self, job: Job, text: str) -> JobEvent:
        return await self._add_remark(job, JobEventKind.NOTE_ADDED, text)

    async def add_message_opened(self, job: Job, kind: MessageKind) -> JobEvent:
        return await self._add_remark(job, JobEventKind.MESSAGE_OPENED, kind.value)

    async def _add_remark(self, job: Job, kind: JobEventKind, note: str) -> JobEvent:
        """A line in the job's history that changes nothing about the job."""
        await self.lock_writes()
        row = JobEventRow(
            job_id=job.id,
            kind=kind.value,
            from_status=job.status.value,
            to_status=job.status.value,
            technician_id=job.technician_id,
            from_technician_id=job.technician_id,
            scheduled_start=job.scheduled_start,
            note=note,
            actor=self._actor,
            created_at=datetime.now(UTC),
        )
        self._session.add(row)
        await self._session.flush()  # assigns the seq
        return _job_event_to_domain(row)

    async def list_job_events_after(
        self, seq: int, limit: int, technician_id: UUID | None = None
    ) -> list[JobEvent]:
        stmt = select(JobEventRow).where(JobEventRow.seq > seq).order_by(JobEventRow.seq)
        if technician_id is not None:
            stmt = stmt.where(
                or_(
                    JobEventRow.technician_id == technician_id,
                    JobEventRow.from_technician_id == technician_id,
                )
            )
        rows = (await self._session.execute(stmt.limit(limit))).scalars().all()
        return [_job_event_to_domain(row) for row in rows]

    async def latest_job_event_seq(self) -> int:
        latest = (await self._session.execute(select(func.max(JobEventRow.seq)))).scalar()
        return int(latest or 0)

    async def get_company(self) -> Company | None:
        row = await self._session.get(CompanyRow, 1, populate_existing=True)
        if row is None:
            return None
        return Company(
            name=row.name,
            address=row.address,
            phone=row.phone,
            email=row.email,
            slip_note=row.slip_note,
            messages={MessageKind(kind): text for kind, text in row.messages.items()},
        )

    async def save_company(self, company: Company) -> None:
        values = {
            "name": company.name,
            "address": company.address,
            "phone": company.phone,
            "email": company.email,
            "slip_note": company.slip_note,
            "messages": {kind.value: text for kind, text in company.messages.items()},
        }
        # One statement: two people saving for the first time cannot collide.
        statement = insert(CompanyRow).values(id=1, **values)
        await self._session.execute(
            statement.on_conflict_do_update(index_elements=[CompanyRow.id], set_=values)
        )

    async def add_dispatch_run(self, run: DispatchRun) -> DispatchRun:
        row = DispatchRunRow(
            id=run.id,
            status=run.status.value,
            assignments=[],
            error=run.error,
            created_at=run.created_at,
        )
        self._session.add(row)
        await self._session.flush()
        return run

    async def list_dispatch_runs(self, limit: int) -> list[DispatchRun]:
        stmt = (
            select(DispatchRunRow)
            .order_by(DispatchRunRow.created_at.desc(), DispatchRunRow.id.desc())
            .limit(limit)
        )
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_dispatch_run_to_domain(row) for row in rows]

    async def get_dispatch_run(self, run_id: UUID) -> DispatchRun | None:
        row = await self._session.get(DispatchRunRow, run_id, populate_existing=True)
        return _dispatch_run_to_domain(row) if row else None

    async def update_dispatch_run(self, run: DispatchRun) -> None:
        row = await self._session.get(DispatchRunRow, run.id)
        if row is None:
            raise ValueError(f"dispatch run {run.id} not found")
        row.status = run.status.value
        row.assignments = [_assignment_to_json(a) for a in run.assignments]
        row.report = _report_to_json(run.report) if run.report else None
        row.error = run.error

    async def list_stale_dispatch_runs(
        self, status: DispatchRunStatus, not_updated_since: datetime
    ) -> list[DispatchRun]:
        stmt = select(DispatchRunRow).where(
            DispatchRunRow.status == status.value, DispatchRunRow.updated_at < not_updated_since
        )
        rows = (await self._session.execute(stmt, execution_options=_FRESH)).scalars().all()
        return [_dispatch_run_to_domain(row) for row in rows]

    async def delete_finished_dispatch_runs(self, before: datetime) -> int:
        result = await self._session.execute(
            delete(DispatchRunRow).where(
                DispatchRunRow.status.in_(_FINISHED), DispatchRunRow.updated_at < before
            )
        )
        return cast(CursorResult[Any], result).rowcount
