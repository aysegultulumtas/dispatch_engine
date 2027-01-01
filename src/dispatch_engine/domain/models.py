"""Core entities. Framework-free on purpose: no Pydantic, no ORM, only rules."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from .exceptions import (
    BookedDuringLeave,
    CapacityExceeded,
    ChargedUnderWarranty,
    CustomerHasOpenJobs,
    DeviceNotOfCustomer,
    FeeBelowPaid,
    HasBookedWork,
    InvalidTransition,
    JobHasPayments,
    NoFeeToCollect,
    PaymentExceedsBalance,
    ServiceTypeExists,
    SkillMismatch,
    TechnicianUnavailable,
    UnderWayDuringLeave,
)
from .geo import GeoPoint
from .scheduling import add_months, check_fit, local_clock, misfits
from .skills import match_key

if TYPE_CHECKING:
    from .explain import RunReport


class Priority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"

    @property
    def rank(self) -> int:
        return _PRIORITY_RANK[self]


_PRIORITY_RANK = {Priority.LOW: 0, Priority.NORMAL: 1, Priority.HIGH: 2, Priority.URGENT: 3}


class JobStatus(StrEnum):
    PENDING = "pending"
    ASSIGNED = "assigned"
    EN_ROUTE = "en_route"
    ON_SITE = "on_site"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


# A technician is committed to these; they hold a slot and block time on the schedule.
OPEN_STATUSES = frozenset({JobStatus.ASSIGNED, JobStatus.EN_ROUTE, JobStatus.ON_SITE})

# Work still ahead of us: waiting or booked, not finished or called off.
UNFINISHED_STATUSES = OPEN_STATUSES | {JobStatus.PENDING}

# Field progress and closing. Assigning, re-assigning and un-assigning carry a
# technician and a time, so they are their own methods (assign_to / unassign).
_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({JobStatus.CANCELLED}),
    JobStatus.ASSIGNED: frozenset({JobStatus.EN_ROUTE, JobStatus.COMPLETED, JobStatus.CANCELLED}),
    JobStatus.EN_ROUTE: frozenset({JobStatus.ON_SITE, JobStatus.COMPLETED, JobStatus.CANCELLED}),
    JobStatus.ON_SITE: frozenset({JobStatus.COMPLETED, JobStatus.CANCELLED}),
}


class VisitOutcome(StrEnum):
    """What kept a visit from finishing the work."""

    CUSTOMER_ABSENT = "customer_absent"
    AWAITING_PARTS = "awaiting_parts"
    RETURN_VISIT = "return_visit"


JOB_NOTES_MAX = 1000  # characters a job's notes can hold


@dataclass(frozen=True)
class TimeWindow:
    """When the technician may arrive (the customer's promised arrival window)."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("time window bounds must be timezone-aware")
        if self.end <= self.start:
            raise ValueError("time window must end after it starts")

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment <= self.end


@dataclass(frozen=True)
class ServiceReport:
    """What was done on a visit: the body of the service slip handed to the customer."""

    work_done: str
    device: str | None = None  # make, model, serial: whatever identifies it
    under_warranty: bool = False
    fee_kurus: int | None = None  # what the customer pays, in kuruş

    def __post_init__(self) -> None:
        if self.fee_kurus is not None and self.fee_kurus < 0:
            raise ValueError("fee cannot be negative")
        if self.under_warranty and self.fee_kurus:
            raise ChargedUnderWarranty("a repair under warranty is free of charge")


class PaymentMethod(StrEnum):
    CASH = "cash"
    CARD = "card"
    TRANSFER = "transfer"  # bank transfer (havale / EFT)


@dataclass
class Payment:
    """Money received for a visit. A mistake is removed (and logged), never edited."""

    job_id: UUID
    amount_kurus: int
    method: PaymentMethod
    received_on: date
    recorded_by: str  # who took or entered it, as in the job history
    note: str | None = None
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if self.amount_kurus <= 0:
            raise ValueError("a payment is more than zero")


class MessageKind(StrEnum):
    """What a customer can be told about their visit (see messages.py)."""

    APPOINTMENT = "appointment"
    ON_THE_WAY = "on_the_way"
    DONE = "done"


@dataclass
class Company:
    """The firm this installation belongs to, as it signs its service slips."""

    name: str
    address: str | None = None
    phone: str | None = None
    email: str | None = None
    slip_note: str | None = None  # printed under every slip: warranty and liability terms
    # The firm's own wording for its messages; a kind that is not here has the standard one.
    messages: dict[MessageKind, str] = field(default_factory=dict)


@dataclass
class ServiceType:
    """A visit the firm sells by name. Picking it fills in a new job, which keeps its
    own copy: a later price or duration is for the jobs after it."""

    name: str
    skill: str
    duration_min: int = 60
    fee_kurus: int | None = None  # None: priced on site
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if self.duration_min <= 0:
            raise ValueError("duration must be positive")
        if self.fee_kurus is not None and self.fee_kurus < 0:
            raise ValueError("fee cannot be negative")

    def ensure_new(self, listed: Iterable[ServiceType]) -> None:
        if any(s.id != self.id and match_key(s.name) == match_key(self.name) for s in listed):
            raise ServiceTypeExists(f"there already is a service type called “{self.name}”")


@dataclass
class Job:
    """A unit of field work.

    Lifecycle: pending -> assigned -> en_route -> on_site -> completed, with
    cancelled reachable from any non-terminal state. An assigned job can be moved
    to another technician or time, or sent back to pending, until the technician
    sets off.

    A job is one visit. One that could not finish the work is completed with an
    outcome, and the work goes on in a follow-up (see leave_incomplete).
    """

    title: str
    skill: str
    id: UUID = field(default_factory=uuid4)
    priority: Priority = Priority.NORMAL
    duration_min: int = 60
    window: TimeWindow | None = None
    location: GeoPoint | None = None
    address: str | None = None
    customer_id: UUID | None = None  # the Customer record, when there is one
    customer_name: str | None = None
    customer_phone: str | None = None
    notes: str | None = None
    device_id: UUID | None = None  # the customer's appliance this visit is for
    device_label: str | None = None  # copied from it, as the technician sees it
    maintenance: bool = False  # finishing it sets the device's next maintenance date
    quoted_fee_kurus: int | None = None  # what the customer was told; owed is the report's fee
    awaiting_parts: bool = False  # a run does not book it until they are here; people may
    follows_job_id: UUID | None = None  # the visit whose work this one carries on
    follows_outcome: VisitOutcome | None = None  # and why that one did not finish it
    status: JobStatus = JobStatus.PENDING
    technician_id: UUID | None = None
    scheduled_start: datetime | None = None
    report: ServiceReport | None = None  # filed on site or after (see file_report)
    completed_at: datetime | None = None
    outcome: VisitOutcome | None = None  # on a completed job: the work is not done, and why
    paid_kurus: int = 0  # the sum of its payments
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if self.duration_min <= 0:
            raise ValueError("duration must be positive")

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.duration_min)

    @property
    def scheduled_end(self) -> datetime | None:
        return None if self.scheduled_start is None else self.scheduled_start + self.duration

    @property
    def when(self) -> datetime:
        """The moment the job is about: when it starts, else when it may start,
        else when it was asked for. Reports and date filters go by its day."""
        return self.scheduled_start or (self.window.start if self.window else self.created_at)

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def is_done(self) -> bool:
        """The work is finished, and not only the visit."""
        return self.status is JobStatus.COMPLETED and self.outcome is None

    @property
    def can_be_planned(self) -> bool:
        """Whether a run may book it."""
        return self.status is JobStatus.PENDING and not self.awaiting_parts

    @property
    def balance_kurus(self) -> int:
        """Still to be collected: the report's fee less what has been paid."""
        fee = self.report.fee_kurus if self.report else None
        return (fee or 0) - self.paid_kurus

    def details(self) -> tuple[object, ...]:
        """What a dispatcher may edit: everything that is not the booking itself."""
        return (
            self.title,
            self.skill,
            self.priority,
            self.duration_min,
            self.window,
            self.location,
            self.address,
            self.customer_id,
            self.customer_name,
            self.customer_phone,
            self.notes,
            self.device_id,
            self.device_label,
            self.maintenance,
            self.quoted_fee_kurus,
            self.awaiting_parts,
        )

    def use_device(self, device: Device) -> None:
        """Point the job at one of its own customer's devices."""
        if device.customer_id != self.customer_id:
            raise DeviceNotOfCustomer(f"{device.label} belongs to another customer")
        self.device_id, self.device_label = device.id, device.label

    def revise(self, updated: Job, technician: Technician | None, booked: Sequence[Job]) -> None:
        """Take over `updated`'s details. A booked job must still fit where it is:
        `technician` holds it, `booked` is their open jobs."""
        if self.status not in (JobStatus.PENDING, JobStatus.ASSIGNED):
            raise InvalidTransition(f"job {self.id} is {self.status}, cannot be edited")
        if technician is not None and self.scheduled_start is not None:
            if updated.skill not in technician.skills:
                raise SkillMismatch(f"{technician.name} lacks skill '{updated.skill}'")
            check_fit(technician, replace(updated, id=self.id), self.scheduled_start, booked)
        self.title = updated.title
        self.skill = updated.skill
        self.priority = updated.priority
        self.duration_min = updated.duration_min
        self.window = updated.window
        self.location = updated.location
        self.address = updated.address
        self.customer_id = updated.customer_id
        self.customer_name = updated.customer_name
        self.customer_phone = updated.customer_phone
        self.notes = updated.notes
        self.device_id = updated.device_id
        self.device_label = updated.device_label
        self.maintenance = updated.maintenance
        self.quoted_fee_kurus = updated.quoted_fee_kurus
        self.awaiting_parts = updated.awaiting_parts

    def follow_customer(self, before: Customer, after: Customer) -> bool:
        """Pick up a corrected name or phone if this job is still ahead and still
        carries the old one (a different contact for the site stays). The address
        is part of the booking and does not move. True if something changed."""
        if self.status not in UNFINISHED_STATUSES:
            return False
        name = after.name if self.customer_name == before.name else self.customer_name
        phone = after.phone if self.customer_phone == before.phone else self.customer_phone
        if (name, phone) == (self.customer_name, self.customer_phone):
            return False
        self.customer_name, self.customer_phone = name, phone
        return True

    def ensure_removable(self) -> None:
        if self.status in OPEN_STATUSES:
            raise InvalidTransition(f"job {self.id} is {self.status}: unassign or cancel it first")
        if self.status is JobStatus.COMPLETED:
            raise InvalidTransition(f"job {self.id} is completed and stays as history")

    def assign_to(self, technician_id: UUID, start: datetime) -> None:
        if self.status not in (JobStatus.PENDING, JobStatus.ASSIGNED):
            raise InvalidTransition(f"job {self.id} is {self.status}, cannot assign")
        self.technician_id = technician_id
        self.scheduled_start = start
        self.status = JobStatus.ASSIGNED

    def unassign(self) -> None:
        if self.status is not JobStatus.ASSIGNED:
            raise InvalidTransition(f"job {self.id} is {self.status}, cannot unassign")
        self.technician_id = None
        self.scheduled_start = None
        self.status = JobStatus.PENDING

    def transition_to(self, target: JobStatus) -> None:
        if target not in _TRANSITIONS.get(self.status, frozenset()):
            raise InvalidTransition(f"job {self.id} is {self.status}, cannot move to {target}")
        if target is JobStatus.CANCELLED and self.paid_kurus:
            raise JobHasPayments("remove the recorded payments before cancelling")
        self.status = target
        if target is JobStatus.COMPLETED:
            self.completed_at = datetime.now(UTC)
        if target in (JobStatus.COMPLETED, JobStatus.CANCELLED):
            self.awaiting_parts = False  # nothing waits for them any more

    def leave_incomplete(self, outcome: VisitOutcome, note: str | None) -> Job:
        """End the visit with the work not done. Returns the job that carries the work on:
        the same details, waiting for a new time, as the hours promised are gone. `note`,
        in the words of whoever was there, heads its notes: which part, when to come."""
        missing = self.awaiting_parts or outcome is VisitOutcome.AWAITING_PARTS
        report = self.report
        settled = report is not None and (report.under_warranty or bool(report.fee_kurus))
        self.transition_to(JobStatus.COMPLETED)
        self.outcome = outcome
        return Job(
            title=self.title,
            skill=self.skill,
            priority=self.priority,
            duration_min=self.duration_min,
            location=self.location,
            address=self.address,
            customer_id=self.customer_id,
            customer_name=self.customer_name,
            customer_phone=self.customer_phone,
            notes=" · ".join(filter(None, (note, self.notes)))[:JOB_NOTES_MAX] or None,
            device_id=self.device_id,
            device_label=self.device_label,
            maintenance=self.maintenance,
            # Charged for this visit, or free under warranty: not to be asked for again.
            quoted_fee_kurus=None if settled else self.quoted_fee_kurus,
            awaiting_parts=missing,
            follows_job_id=self.id,
            follows_outcome=outcome,
        )

    def file_report(self, report: ServiceReport) -> None:
        """Record or correct what the visit did; there has to have been a visit."""
        if self.status not in (JobStatus.ON_SITE, JobStatus.COMPLETED):
            raise InvalidTransition(f"job {self.id} is {self.status}, there is no visit to report")
        if (report.fee_kurus or 0) < self.paid_kurus:
            raise FeeBelowPaid("the fee cannot be less than what was already collected")
        self.report = report

    def record_payment(self, amount_kurus: int) -> None:
        if self.status not in (JobStatus.ON_SITE, JobStatus.COMPLETED):
            raise InvalidTransition(f"job {self.id} is {self.status}, there is no visit to pay for")
        if not (self.report and self.report.fee_kurus):
            raise NoFeeToCollect("write the fee in the service report first")
        if amount_kurus > self.balance_kurus:
            raise PaymentExceedsBalance("that is more than is still owed")
        self.paid_kurus += amount_kurus

    def remove_payment(self, payment: Payment) -> None:
        self.paid_kurus -= payment.amount_kurus

    def complete(self) -> None:
        self.transition_to(JobStatus.COMPLETED)


@dataclass
class Customer:
    """Someone we visit, kept so their details are typed once. A job copies them
    when it is booked and keeps its copy: history says what was true then."""

    name: str
    id: UUID = field(default_factory=uuid4)
    phone: str | None = None
    address: str | None = None
    location: GeoPoint | None = None
    notes: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def revise(self, updated: Customer, jobs: Sequence[Job]) -> list[Job]:
        """Take over `updated`'s details; returns the jobs that changed with them."""
        changed = [job for job in jobs if job.follow_customer(self, updated)]
        self.name = updated.name
        self.phone = updated.phone
        self.address = updated.address
        self.location = updated.location
        self.notes = updated.notes
        return changed

    def ensure_removable(self, jobs: Sequence[Job]) -> None:
        if ahead := sum(job.status in UNFINISHED_STATUSES for job in jobs):
            raise CustomerHasOpenJobs(f"{self.name} still has {ahead} unfinished job(s)")


@dataclass
class Device:
    """An appliance at a customer's: what gets maintained, and when it is due again."""

    customer_id: UUID
    name: str  # make and model, as the firm calls it
    skill: str  # what a technician needs to service it
    id: UUID = field(default_factory=uuid4)
    serial_number: str | None = None
    warranty_until: date | None = None
    interval_months: int | None = 12  # None: no periodic maintenance
    last_maintenance_on: date | None = None
    next_due_on: date | None = None  # None: not on the maintenance list
    notes: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def label(self) -> str:
        return f"{self.name} · {self.serial_number}" if self.serial_number else self.name

    def due_after(self, day: date) -> date | None:
        """When maintenance done on `day` comes due again."""
        return None if self.interval_months is None else add_months(day, self.interval_months)

    def plan(self) -> None:
        """Fill in the next date from the last visit, unless one is already set."""
        if self.next_due_on is None and self.last_maintenance_on:
            self.next_due_on = self.due_after(self.last_maintenance_on)

    def revise(self, updated: Device, jobs: Sequence[Job]) -> list[Job]:
        """Take over `updated`'s details; returns the unfinished jobs that changed
        with them. A next date nobody retyped follows a new interval or last visit."""
        due = updated.next_due_on
        base = (updated.interval_months, updated.last_maintenance_on)
        if due == self.next_due_on and base != (self.interval_months, self.last_maintenance_on):
            if updated.interval_months is None or updated.last_maintenance_on:
                due = None  # recomputed below, or no longer due at all
        old_label = self.label
        self.name = updated.name
        self.skill = updated.skill
        self.serial_number = updated.serial_number
        self.warranty_until = updated.warranty_until
        self.interval_months = updated.interval_months
        self.last_maintenance_on = updated.last_maintenance_on
        self.next_due_on = due
        self.notes = updated.notes
        self.plan()
        changed = [
            j
            for j in jobs
            if j.status in UNFINISHED_STATUSES
            and j.device_label == old_label
            and old_label != self.label
        ]
        for job in changed:
            job.device_label = self.label
        return changed

    def record_maintenance(self, day: date) -> None:
        """A maintenance visit was done on `day`."""
        if self.last_maintenance_on and day < self.last_maintenance_on:
            return  # an older visit, ticked off late
        self.last_maintenance_on = day
        self.next_due_on = self.due_after(day)


class JobEventKind(StrEnum):
    CREATED = "created"  # the job entered the system; from_status == to_status
    STATUS_CHANGED = "status_changed"
    RESCHEDULED = "rescheduled"  # same status, new technician and/or start time
    NOTE_ADDED = "note_added"  # a remark from the field or the office; status unchanged
    EDITED = "edited"  # details changed; status and booking unchanged
    REPORTED = "reported"  # the service slip was filled in or corrected
    DELETED = "deleted"  # removed from the board; the row and its history stay
    PAID = "paid"  # a payment was recorded; note is "<method> <kuruş>"
    PAYMENT_REMOVED = "payment_removed"  # and one taken back, same note
    # Somebody opened a message to the customer in WhatsApp; note is its MessageKind.
    # Whether they then sent it cannot be known here.
    MESSAGE_OPENED = "message_opened"


@dataclass
class JobEvent:
    """Append-only audit record: one change to one job, and who made it
    ("api" for a request, "worker:<run_id>" for a batch run)."""

    job_id: UUID
    from_status: JobStatus
    to_status: JobStatus
    technician_id: UUID | None
    actor: str
    kind: JobEventKind = JobEventKind.STATUS_CHANGED
    scheduled_start: datetime | None = None
    from_technician_id: UUID | None = None  # who held it before, for moves and unassigns
    note: str | None = None  # the text of a NOTE_ADDED event
    seq: int = 0  # position in the global change feed, assigned when stored
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class Leave:
    """Hours or whole days a technician is away. Why is never asked: that somebody is
    ill is health data, and the plan only needs to know when."""

    start: datetime
    end: datetime
    id: UUID = field(default_factory=uuid4)

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("leave must be timezone-aware")
        if self.end <= self.start:
            raise ValueError("leave must end after it starts")


@dataclass
class Technician:
    """A worker with skills, a daily shift, a home base and a cap on open jobs."""

    name: str
    max_jobs: int
    skills: frozenset[str]
    id: UUID = field(default_factory=uuid4)
    home: GeoPoint | None = None
    shift_start: time = time(8, 0)
    shift_end: time = time(17, 0)
    break_start: time | None = None  # the same break every working day; None: no break
    break_end: time | None = None
    days_off: frozenset[int] = frozenset()  # every week; Monday is 1 and Sunday 7
    leaves: list[Leave] = field(default_factory=list)  # in order; those over are left out
    active: bool = True
    job_ids: list[UUID] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if self.shift_end <= self.shift_start:
            raise ValueError("shift must end after it starts (overnight shifts are not supported)")
        if (self.break_start is None) != (self.break_end is None):
            raise ValueError("a break needs both its start and its end")
        if self.break_start is not None and self.break_end is not None:
            if not self.shift_start <= self.break_start < self.break_end <= self.shift_end:
                raise ValueError("the break must be inside the shift")
        if not self.days_off <= frozenset(range(1, 8)):
            raise ValueError("days off are numbered 1 (Monday) to 7 (Sunday)")

    @property
    def load(self) -> int:
        return len(self.job_ids)

    def revise(self, updated: Technician, open_jobs: Sequence[Job]) -> None:
        """Take over `updated`'s details, unless work already booked would break."""
        if open_jobs and not updated.active:
            raise HasBookedWork(f"{self.name} still has {len(open_jobs)} booked job(s)")
        if missing := {j.skill for j in open_jobs} - updated.skills:
            raise SkillMismatch(f"{self.name} has booked work needing {', '.join(sorted(missing))}")
        if len(open_jobs) > updated.max_jobs:
            raise CapacityExceeded(f"{self.name} already holds {len(open_jobs)} jobs")
        if out := misfits(replace(updated, leaves=self.leaves), open_jobs):
            job, conflict = out[0]
            assert job.scheduled_start is not None and job.scheduled_end is not None
            raise type(conflict)(
                f"'{job.title}' is booked {local_clock(job.scheduled_start)}–"
                f"{local_clock(job.scheduled_end)}: {conflict}",
                [job for job, _ in out],
            )
        self.name = updated.name
        self.max_jobs = updated.max_jobs
        self.skills = updated.skills
        self.home = updated.home
        self.shift_start = updated.shift_start
        self.shift_end = updated.shift_end
        self.break_start = updated.break_start
        self.break_end = updated.break_end
        self.days_off = updated.days_off
        self.active = updated.active

    def go_on_leave(
        self, leave: Leave, open_jobs: Sequence[Job], release: bool = False
    ) -> list[Job]:
        """Note the leave. Work booked for that time stops it, unless it may go back to
        the queue (`release`); work they have set off for always does. Returns what went
        back: also a job next to the leave that could no longer be driven to in time."""
        leaves = sorted([*self.leaves, leave], key=lambda each: each.start)
        booked = [job for job, _ in misfits(replace(self, leaves=leaves), open_jobs)]
        if under_way := [job for job in booked if job.status is not JobStatus.ASSIGNED]:
            raise UnderWayDuringLeave(
                f"{self.name} has already set off for '{under_way[0].title}'", under_way
            )
        if booked and not release:
            raise BookedDuringLeave(f"{self.name} has {len(booked)} job(s) booked then", booked)
        for job in booked:
            job.unassign()
            self.release(job)
        self.leaves = leaves
        return booked

    def ensure_removable(self, open_jobs: Sequence[Job]) -> None:
        if open_jobs:
            raise HasBookedWork(f"{self.name} still has {len(open_jobs)} booked job(s)")

    def has_capacity(self) -> bool:
        return self.load < self.max_jobs

    def can_take(self, job: Job) -> bool:
        """Skill, availability and a free slot — everything except the clock."""
        return (
            self.active
            and job.skill in self.skills
            and (job.id in self.job_ids or self.has_capacity())
        )

    def take(
        self,
        job: Job,
        start: datetime,
        booked: Sequence[Job],
        not_before: datetime | None = None,
    ) -> None:
        """Assign (or move) the job to this technician at `start`, or refuse loudly.

        `booked` is this technician's open jobs; the new start must fit around
        them, drive time included (see scheduling.check_fit).
        """
        if not self.active:
            raise TechnicianUnavailable(f"{self.name} is not active")
        if job.skill not in self.skills:
            raise SkillMismatch(f"{self.name} lacks skill '{job.skill}'")
        if job.id not in self.job_ids and not self.has_capacity():
            raise CapacityExceeded(f"{self.name} is at capacity ({self.max_jobs})")
        check_fit(self, job, start, booked, not_before)
        job.assign_to(self.id, start)  # validates the job's own state
        if job.id not in self.job_ids:
            self.job_ids.append(job.id)

    def release(self, job: Job) -> None:
        """Free the slot once the job is no longer open for this technician."""
        if job.id in self.job_ids:
            self.job_ids.remove(job.id)


class DispatchRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass
class Assignment:
    """One job handed to one technician at a start time, produced by a DispatchRun."""

    job_id: UUID
    technician_id: UUID
    scheduled_start: datetime | None = None  # None only on runs recorded before scheduling
    travel_minutes: int = 0  # the drive to this job: from home, or from the previous job
    distance_km: float = 0.0
    previous_job_id: UUID | None = None


@dataclass
class DispatchRun:
    """A background 'dispatch every pending job' request. Lifecycle:
    queued -> running -> (succeeded | failed). Runs in a worker (see
    dispatch_engine.worker); the API only creates and polls these."""

    id: UUID = field(default_factory=uuid4)
    status: DispatchRunStatus = DispatchRunStatus.QUEUED
    assignments: list[Assignment] = field(default_factory=list)
    report: RunReport | None = None  # why it did what it did (see explain.py)
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def job_ids(self) -> set[UUID]:
        """Every job the outcome mentions: booked, driven from, left waiting, in the way."""
        ids = {a.job_id for a in self.assignments}
        ids |= {a.previous_job_id for a in self.assignments if a.previous_job_id}
        for left in self.report.unplaced if self.report else []:
            ids |= {left.job_id, *left.blocking_job_ids}
        return ids

    def start(self) -> None:
        if self.status is not DispatchRunStatus.QUEUED:
            raise InvalidTransition(f"dispatch run {self.id} is {self.status}, cannot start")
        self.status = DispatchRunStatus.RUNNING

    def succeed(self, assignments: list[Assignment], report: RunReport | None = None) -> None:
        if self.status is not DispatchRunStatus.RUNNING:
            raise InvalidTransition(f"dispatch run {self.id} is {self.status}, cannot succeed")
        self.assignments = assignments
        self.report = report
        self.status = DispatchRunStatus.SUCCEEDED

    def fail(self, error: str) -> None:
        if self.status is not DispatchRunStatus.RUNNING:
            raise InvalidTransition(f"dispatch run {self.id} is {self.status}, cannot fail")
        self.error = error
        self.status = DispatchRunStatus.FAILED
