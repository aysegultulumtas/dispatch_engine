"""Request/response contracts. Shape and type checks only; business rules live in domain/."""

from datetime import UTC, date, datetime, time
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import Query
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from dispatch_engine.domain import (
    JOB_NOTES_MAX,
    STANDARD_MESSAGES,
    Company,
    Customer,
    CustomerMessage,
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
    RunReport,
    ServiceReport,
    ServiceType,
    Technician,
    TimeWindow,
    UnplacedReason,
    VisitOutcome,
    day_bounds,
    local_day,
    own_wording,
)
from dispatch_engine.infra.accounts import MIN_PASSWORD, Account, Role

# Dates the calendar maths can work with. A job dated year 9999 used to be stored
# and then fail every batch run, so the edges are refused on the way in.
EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)
LATEST = datetime(2100, 1, 1, tzinfo=UTC)
Day = Annotated[date, Field(ge=EARLIEST.date(), lt=LATEST.date())]
_BY_DAY = "by the day a job is booked for, else its window's, else the day it was entered"
FirstDay = Annotated[Day | None, Query(alias="from", description=f"from this day on, {_BY_DAY}")]
LastDay = Annotated[Day | None, Query(alias="to", description=f"up to and including, {_BY_DAY}")]


def _plausible(moment: datetime) -> datetime:
    if not EARLIEST <= moment < LATEST:
        raise ValueError(f"must be between {EARLIEST.year} and {LATEST.year - 1}")
    return moment


Moment = Annotated[AwareDatetime, AfterValidator(_plausible)]


def _storable(value: object) -> object:
    for text in value if isinstance(value, list) else [value]:
        if isinstance(text, str):
            if "\x00" in text:
                raise ValueError("text cannot contain a NUL character")
            text.encode()  # half a surrogate pair raises, which is a ValueError
    return value


class RequestModel(BaseModel):
    """Base of every request body: text must be something the database can store."""

    @field_validator("*")
    @classmethod
    def _check_text(cls, value: object) -> object:
        return _storable(value)


SearchText = Annotated[str, Field(max_length=100), AfterValidator(_storable)]
NonEmptyStr = Annotated[str, Field(min_length=1, max_length=100)]
# For what is compared with others of its kind: spaces alone are no answer.
Trimmed = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Kurus = Annotated[int, Field(ge=0, le=100_000_000)]  # up to 1 000 000 TL
Latitude = Annotated[float, Field(ge=-90, le=90)]
Longitude = Annotated[float, Field(ge=-180, le=180)]


def _both_or_neither(a: object, b: object, what: str) -> None:
    if (a is None) != (b is None):
        raise ValueError(f"{what} must be given together")


class TechnicianCreate(RequestModel):
    name: NonEmptyStr
    max_jobs: int = Field(ge=1, le=100)
    skills: list[Trimmed] = Field(min_length=1)
    home_lat: Latitude | None = None
    home_lng: Longitude | None = None
    shift_start: time = time(8, 0)
    shift_end: time = time(17, 0)
    break_start: time | None = None  # a daily break inside the shift; both or neither
    break_end: time | None = None
    days_off: list[int] = []  # every week: 1 is Monday, 7 is Sunday
    active: bool = True

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _both_or_neither(self.home_lat, self.home_lng, "home_lat and home_lng")
        hours = (self.shift_start, self.shift_end, self.break_start, self.break_end)
        if any(at is not None and at.tzinfo for at in hours):
            raise ValueError("shift and break times are wall-clock times, without an offset")
        if self.shift_end <= self.shift_start:
            raise PydanticCustomError("shift_order", "shift_end must be after shift_start")
        self.to_domain()  # which refuses a break outside the shift and an eighth weekday
        return self

    def to_domain(self) -> Technician:
        return Technician(
            name=self.name,
            max_jobs=self.max_jobs,
            skills=frozenset(self.skills),
            home=GeoPoint(self.home_lat, self.home_lng)
            if self.home_lat is not None and self.home_lng is not None
            else None,
            shift_start=self.shift_start,
            shift_end=self.shift_end,
            break_start=self.break_start,
            break_end=self.break_end,
            days_off=frozenset(self.days_off),
            active=self.active,
        )


class LeaveCreate(RequestModel):
    """Time off, whole days from midnight to midnight. Work booked for that time stops it
    (409, naming the jobs) unless `release_jobs` lets that work go back to the queue."""

    starts_at: Moment
    ends_at: Moment
    release_jobs: bool = False

    @model_validator(mode="after")
    def _ahead(self) -> Self:
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if self.ends_at <= day_bounds(local_day(datetime.now(UTC)))[0]:
            raise ValueError("this was over before today")
        return self

    def to_domain(self) -> Leave:
        return Leave(self.starts_at, self.ends_at)


class LeaveRead(BaseModel):
    id: UUID
    starts_at: datetime
    ends_at: datetime

    @classmethod
    def from_domain(cls, leave: Leave) -> "LeaveRead":
        return cls(id=leave.id, starts_at=leave.start, ends_at=leave.end)


class TechnicianRead(BaseModel):
    id: UUID
    name: str
    max_jobs: int
    skills: list[str]
    load: int
    home_lat: float | None
    home_lng: float | None
    shift_start: time
    shift_end: time
    break_start: time | None
    break_end: time | None
    days_off: list[int]
    leaves: list[LeaveRead]  # in order; not what was over before today
    active: bool

    @classmethod
    def from_domain(cls, t: Technician) -> "TechnicianRead":
        return cls(
            id=t.id,
            name=t.name,
            max_jobs=t.max_jobs,
            skills=sorted(t.skills),
            load=t.load,
            home_lat=t.home.lat if t.home else None,
            home_lng=t.home.lng if t.home else None,
            shift_start=t.shift_start,
            shift_end=t.shift_end,
            break_start=t.break_start,
            break_end=t.break_end,
            days_off=sorted(t.days_off),
            leaves=[LeaveRead.from_domain(leave) for leave in t.leaves],
            active=t.active,
        )


class CustomerCreate(RequestModel):
    name: NonEmptyStr
    phone: Annotated[str, Field(max_length=30)] | None = None
    address: Annotated[str, Field(max_length=200)] | None = None
    lat: Latitude | None = None
    lng: Longitude | None = None
    notes: Annotated[str, Field(max_length=1000)] | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _both_or_neither(self.lat, self.lng, "lat and lng")
        return self

    def to_domain(self) -> Customer:
        return Customer(
            name=self.name,
            phone=self.phone,
            address=self.address,
            location=GeoPoint(self.lat, self.lng)
            if self.lat is not None and self.lng is not None
            else None,
            notes=self.notes,
        )


class CustomerRead(BaseModel):
    id: UUID
    name: str
    phone: str | None
    address: str | None
    lat: float | None
    lng: float | None
    notes: str | None

    @classmethod
    def from_domain(cls, c: Customer) -> "CustomerRead":
        return cls(
            id=c.id,
            name=c.name,
            phone=c.phone,
            address=c.address,
            lat=c.location.lat if c.location else None,
            lng=c.location.lng if c.location else None,
            notes=c.notes,
        )


class CustomerListed(CustomerRead):
    """A customer in the list, with how much there is behind the name."""

    jobs: int
    unfinished: int
    devices: int

    @classmethod
    def with_tally(cls, c: Customer, tally: CustomerTally) -> "CustomerListed":
        return cls(
            **CustomerRead.from_domain(c).model_dump(),
            jobs=tally.jobs,
            unfinished=tally.unfinished,
            devices=tally.devices,
        )


class DeviceDetails(RequestModel):
    """A customer's appliance. `next_due_on` empty: worked out from the last
    maintenance and the interval (no interval: no periodic maintenance)."""

    name: NonEmptyStr
    skill: Trimmed
    serial_number: Annotated[str, Field(max_length=60)] | None = None
    warranty_until: Day | None = None
    interval_months: Annotated[int, Field(ge=1, le=60)] | None = 12
    last_maintenance_on: Day | None = None
    next_due_on: Day | None = None
    notes: Annotated[str, Field(max_length=500)] | None = None

    def to_domain(self, customer_id: UUID) -> Device:
        return Device(
            customer_id=customer_id,
            name=self.name,
            skill=self.skill,
            serial_number=(self.serial_number or "").strip() or None,
            warranty_until=self.warranty_until,
            interval_months=self.interval_months,
            last_maintenance_on=self.last_maintenance_on,
            next_due_on=self.next_due_on,
            notes=self.notes,
        )


class DeviceCreate(DeviceDetails):
    customer_id: UUID


class DeviceRead(BaseModel):
    id: UUID
    customer_id: UUID
    name: str
    skill: str
    serial_number: str | None
    label: str
    warranty_until: date | None
    interval_months: int | None
    last_maintenance_on: date | None
    next_due_on: date | None
    notes: str | None

    @classmethod
    def from_domain(cls, d: Device) -> "DeviceRead":
        return cls(
            id=d.id,
            customer_id=d.customer_id,
            name=d.name,
            skill=d.skill,
            serial_number=d.serial_number,
            label=d.label,
            warranty_until=d.warranty_until,
            interval_months=d.interval_months,
            last_maintenance_on=d.last_maintenance_on,
            next_due_on=d.next_due_on,
            notes=d.notes,
        )


class ImportRowError(BaseModel):
    row: int  # as the spreadsheet numbers it: the header is row 1
    column: str | None  # the header as the file writes it; null for the whole row
    code: str  # stable and machine-readable; `message` is for people
    message: str


class ImportSkippedRow(BaseModel):
    row: int
    name: str


class ImportResult(BaseModel):
    """What an import added, or what a preview says it would add."""

    added: int
    names: list[str]  # the first few, to check the file was read correctly
    without_location: int  # added records with no point on the map
    skipped: list[ImportSkippedRow]  # already registered, or repeated in the file
    errors: list[ImportRowError]
    ignored_columns: list[str]
    without_due_date: int = 0  # added devices that are on no maintenance list
    unknown_skills: list[str] = []  # asked for by added devices, held by no technician


class JobCreate(RequestModel):
    title: Annotated[str, Field(min_length=1, max_length=200)]
    skill: Trimmed
    priority: Priority = Priority.NORMAL
    duration_min: int = Field(default=60, ge=5, le=480)
    window_start: Moment | None = None
    window_end: Moment | None = None
    lat: Latitude | None = None
    lng: Longitude | None = None
    address: Annotated[str, Field(max_length=200)] | None = None
    customer_id: UUID | None = None  # links the record; the fields below are this visit's
    customer_name: Annotated[str, Field(max_length=100)] | None = None
    customer_phone: Annotated[str, Field(max_length=30)] | None = None
    notes: Annotated[str, Field(max_length=JOB_NOTES_MAX)] | None = None
    device_id: UUID | None = None  # one of the customer's appliances
    maintenance: bool = False  # a periodic maintenance visit for that device
    quoted_fee_kurus: Kurus | None = None  # what the customer was told it will cost
    awaiting_parts: bool = False  # a run does not book it while this is on

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.maintenance and self.device_id is None:
            raise ValueError("a maintenance visit needs device_id")
        _both_or_neither(self.lat, self.lng, "lat and lng")
        _both_or_neither(self.window_start, self.window_end, "window_start and window_end")
        if self.window_start and self.window_end and self.window_end <= self.window_start:
            raise ValueError("window_end must be after window_start")
        return self

    def to_domain(self) -> Job:
        return Job(
            title=self.title,
            skill=self.skill,
            priority=self.priority,
            duration_min=self.duration_min,
            window=TimeWindow(self.window_start, self.window_end)
            if self.window_start and self.window_end
            else None,
            location=GeoPoint(self.lat, self.lng)
            if self.lat is not None and self.lng is not None
            else None,
            address=self.address,
            customer_id=self.customer_id,
            customer_name=self.customer_name,
            customer_phone=self.customer_phone,
            notes=self.notes,
            maintenance=self.maintenance,
            quoted_fee_kurus=self.quoted_fee_kurus,
            awaiting_parts=self.awaiting_parts,
        )


class ServiceTypeWrite(RequestModel):
    name: Trimmed
    skill: Trimmed
    duration_min: int = Field(default=60, ge=5, le=480)
    fee_kurus: Kurus | None = None  # empty: priced on site

    def to_domain(self) -> ServiceType:
        return ServiceType(
            name=self.name,
            skill=self.skill,
            duration_min=self.duration_min,
            fee_kurus=self.fee_kurus,
        )


class ServiceTypeRead(BaseModel):
    id: UUID
    name: str
    skill: str
    duration_min: int
    fee_kurus: int | None

    @classmethod
    def from_domain(cls, s: ServiceType) -> "ServiceTypeRead":
        return cls(
            id=s.id,
            name=s.name,
            skill=s.skill,
            duration_min=s.duration_min,
            fee_kurus=s.fee_kurus,
        )


class StarterSetRead(BaseModel):
    key: str
    name: str  # of the trade
    services: list[str]  # the names of what it would add


class ServiceReportWrite(RequestModel):
    """What the visit did, as it will appear on the service slip."""

    work_done: Annotated[str, Field(min_length=1, max_length=2000)]
    device: Annotated[str, Field(max_length=200)] | None = None
    under_warranty: bool = False
    fee_kurus: Kurus | None = None

    @model_validator(mode="after")
    def _not_blank(self) -> Self:
        self.work_done = self.work_done.strip()
        if not self.work_done:
            raise ValueError("say what was done")
        return self

    def to_domain(self) -> ServiceReport:
        return ServiceReport(
            work_done=self.work_done,
            device=(self.device or "").strip() or None,
            under_warranty=self.under_warranty,
            fee_kurus=self.fee_kurus,
        )


class ServiceReportRead(BaseModel):
    work_done: str
    device: str | None
    under_warranty: bool
    fee_kurus: int | None

    @classmethod
    def from_domain(cls, r: ServiceReport) -> "ServiceReportRead":
        return cls(
            work_done=r.work_done,
            device=r.device,
            under_warranty=r.under_warranty,
            fee_kurus=r.fee_kurus,
        )


class PaymentCreate(RequestModel):
    amount_kurus: Annotated[int, Field(gt=0, le=100_000_000)]
    method: PaymentMethod
    received_on: Day | None = None  # empty: today; the office may date it back
    note: Annotated[str, Field(max_length=300)] | None = None


class PaymentRead(BaseModel):
    id: UUID
    job_id: UUID
    amount_kurus: int
    method: PaymentMethod
    received_on: date
    note: str | None
    recorded_by: str
    created_at: datetime

    @classmethod
    def from_domain(cls, p: Payment) -> "PaymentRead":
        return cls(
            id=p.id,
            job_id=p.job_id,
            amount_kurus=p.amount_kurus,
            method=p.method,
            received_on=p.received_on,
            note=p.note,
            recorded_by=p.recorded_by,
            created_at=p.created_at,
        )


class CollectedPayment(PaymentRead):
    job_title: str
    customer_name: str | None


class MoneySummaryRead(BaseModel):
    owed_kurus: int  # on visits already made, whenever that was
    owed_jobs: int
    collected: dict[PaymentMethod, int]  # since the day asked for, in kuruş

    @classmethod
    def from_domain(cls, m: MoneySummary) -> "MoneySummaryRead":
        return cls(owed_kurus=m.owed_kurus, owed_jobs=m.owed_jobs, collected=dict(m.collected))


class CompanyWrite(RequestModel):
    name: NonEmptyStr
    address: Annotated[str, Field(max_length=200)] | None = None
    phone: Annotated[str, Field(max_length=30)] | None = None
    email: Annotated[str, Field(max_length=254)] | None = None
    slip_note: Annotated[str, Field(max_length=1500)] | None = None
    # Left out or empty: back to the standard text.
    messages: dict[
        MessageKind, Annotated[str, Field(max_length=600), AfterValidator(_storable)]
    ] = Field(default_factory=dict)

    def to_domain(self) -> Company:
        return Company(
            name=self.name,
            address=self.address,
            phone=self.phone,
            email=self.email,
            slip_note=self.slip_note,
            messages=own_wording(self.messages),
        )


class CompanyRead(BaseModel):
    name: str
    address: str | None
    phone: str | None
    email: str | None
    slip_note: str | None

    @classmethod
    def from_domain(cls, c: Company) -> "CompanyRead":
        return cls(
            name=c.name,
            address=c.address,
            phone=c.phone,
            email=c.email,
            slip_note=c.slip_note,
        )


class CompanySettings(CompanyRead):
    """`name` is empty until somebody fills the details in. `messages` are the texts
    customers get now: the firm's own where it wrote one, else the standard."""

    messages: dict[MessageKind, str]

    @classmethod
    def of(cls, company: Company | None) -> "CompanySettings":
        company = company or Company(name="")
        return cls(
            **CompanyRead.from_domain(company).model_dump(),
            messages=STANDARD_MESSAGES | company.messages,
        )


class CustomerMessageRead(BaseModel):
    """`url` opens WhatsApp with the text written, for a person to read and send. It is
    null when the customer left no number that could open."""

    kind: MessageKind
    text: str
    url: str | None

    @classmethod
    def from_domain(cls, m: CustomerMessage) -> "CustomerMessageRead":
        return cls(kind=m.kind, text=m.text, url=m.url)


class MessageOpened(RequestModel):
    kind: MessageKind


class JobRead(BaseModel):
    id: UUID
    title: str
    skill: str
    status: JobStatus
    technician_id: UUID | None
    priority: Priority
    duration_min: int
    window_start: datetime | None
    window_end: datetime | None
    lat: float | None
    lng: float | None
    address: str | None
    customer_id: UUID | None
    customer_name: str | None
    customer_phone: str | None
    notes: str | None
    device_id: UUID | None
    device_label: str | None
    maintenance: bool
    quoted_fee_kurus: int | None  # told when it was booked; what is owed is report.fee_kurus
    awaiting_parts: bool  # a run leaves it in the queue until they are here
    follows_job_id: UUID | None  # the visit that could not finish this work
    follows_outcome: VisitOutcome | None  # and why it could not
    scheduled_start: datetime | None
    scheduled_end: datetime | None
    report: ServiceReportRead | None
    completed_at: datetime | None
    outcome: VisitOutcome | None  # on a completed job: the work is not done, and why
    paid_kurus: int  # collected so far; the rest of report.fee_kurus is owed
    created_at: datetime

    @classmethod
    def from_domain(cls, j: Job) -> "JobRead":
        return cls(
            id=j.id,
            title=j.title,
            skill=j.skill,
            status=j.status,
            technician_id=j.technician_id,
            priority=j.priority,
            duration_min=j.duration_min,
            window_start=j.window.start if j.window else None,
            window_end=j.window.end if j.window else None,
            lat=j.location.lat if j.location else None,
            lng=j.location.lng if j.location else None,
            address=j.address,
            customer_id=j.customer_id,
            customer_name=j.customer_name,
            customer_phone=j.customer_phone,
            notes=j.notes,
            device_id=j.device_id,
            device_label=j.device_label,
            maintenance=j.maintenance,
            quoted_fee_kurus=j.quoted_fee_kurus,
            awaiting_parts=j.awaiting_parts,
            follows_job_id=j.follows_job_id,
            follows_outcome=j.follows_outcome,
            scheduled_start=j.scheduled_start,
            scheduled_end=j.scheduled_end,
            report=ServiceReportRead.from_domain(j.report) if j.report else None,
            completed_at=j.completed_at,
            outcome=j.outcome,
            paid_kurus=j.paid_kurus,
            created_at=j.created_at,
        )


class JobInTheWay(BaseModel):
    """Booked work that a refused change ran into."""

    id: UUID
    title: str
    scheduled_start: datetime | None

    @classmethod
    def from_domain(cls, j: Job) -> "JobInTheWay":
        return cls(id=j.id, title=j.title, scheduled_start=j.scheduled_start)


class MyJobRead(JobRead):
    """A job on its technician's own list, with what its customer can be told now."""

    message: CustomerMessageRead | None

    @classmethod
    def with_message(cls, j: Job, message: CustomerMessage | None) -> "MyJobRead":
        return cls(
            **JobRead.from_domain(j).model_dump(),
            message=CustomerMessageRead.from_domain(message) if message else None,
        )


class ServiceSlipRead(BaseModel):
    """Everything the printed slip shows. `company` is null until it is filled in,
    `technician_name` when nobody holds the job any more."""

    company: CompanyRead | None
    job: JobRead
    technician_name: str | None


class PlannedVisit(BaseModel):
    """The unfinished maintenance job already opened for a device."""

    id: UUID
    status: JobStatus
    scheduled_start: datetime | None


class MaintenanceItem(BaseModel):
    """A device whose maintenance is due, with whom to call."""

    device: DeviceRead
    customer: CustomerRead
    job: PlannedVisit | None


class AssignRequest(RequestModel):
    """Assign a pending job, or move an assigned one to another technician or time."""

    technician_id: UUID
    scheduled_start: Moment


class NoteCreate(RequestModel):
    text: Annotated[str, Field(min_length=1, max_length=1000)]

    @model_validator(mode="after")
    def _not_blank(self) -> Self:
        self.text = self.text.strip()
        if not self.text:
            raise ValueError("a note needs some text")
        return self


class IncompleteVisit(RequestModel):
    """Why the visit ended with the work not done; for a missing part, the note says which."""

    outcome: VisitOutcome
    note: Annotated[str, Field(max_length=500)] | None = None

    @model_validator(mode="after")
    def _part_is_named(self) -> Self:
        self.note = (self.note or "").strip() or None
        if self.outcome is VisitOutcome.AWAITING_PARTS and self.note is None:
            raise ValueError("say which part is missing")
        return self


class TransitionRequest(RequestModel):
    to: Literal[JobStatus.EN_ROUTE, JobStatus.ON_SITE, JobStatus.COMPLETED, JobStatus.CANCELLED]


class JobEventRead(BaseModel):
    id: UUID
    seq: int
    job_id: UUID
    kind: JobEventKind
    from_status: JobStatus
    to_status: JobStatus
    technician_id: UUID | None
    from_technician_id: UUID | None
    scheduled_start: datetime | None
    note: str | None
    actor: str
    created_at: datetime

    @classmethod
    def from_domain(cls, e: JobEvent) -> "JobEventRead":
        return cls(
            id=e.id,
            seq=e.seq,
            job_id=e.job_id,
            kind=e.kind,
            from_status=e.from_status,
            to_status=e.to_status,
            technician_id=e.technician_id,
            from_technician_id=e.from_technician_id,
            scheduled_start=e.scheduled_start,
            note=e.note,
            actor=e.actor,
            created_at=e.created_at,
        )


class AssignmentRead(BaseModel):
    job_id: UUID
    technician_id: UUID
    scheduled_start: datetime | None
    travel_minutes: int  # the drive to this job, from home or from previous_job_id
    distance_km: float
    previous_job_id: UUID | None


class UnplacedRead(BaseModel):
    job_id: UUID
    reason: UnplacedReason
    detail: str
    blocking_job_ids: list[UUID]


class RunReportRead(BaseModel):
    """Why the run did what it did, next to sending the nearest technician."""

    considered: int
    drive_minutes: int
    drive_km: float
    baseline_placed: int
    baseline_drive_minutes: int
    baseline_drive_km: float
    unplaced: list[UnplacedRead]

    @classmethod
    def from_domain(cls, r: RunReport) -> "RunReportRead":
        return cls(
            considered=r.considered,
            drive_minutes=r.drive_minutes,
            drive_km=r.drive_km,
            baseline_placed=r.baseline_placed,
            baseline_drive_minutes=r.baseline_drive_minutes,
            baseline_drive_km=r.baseline_drive_km,
            unplaced=[
                UnplacedRead(
                    job_id=u.job_id,
                    reason=u.reason,
                    detail=u.detail,
                    blocking_job_ids=list(u.blocking_job_ids),
                )
                for u in r.unplaced
            ],
        )


class DispatchRunRead(BaseModel):
    id: UUID
    status: DispatchRunStatus
    assignments: list[AssignmentRead]
    report: RunReportRead | None
    error: str | None
    created_at: datetime

    @classmethod
    def from_domain(cls, r: DispatchRun) -> "DispatchRunRead":
        return cls(
            id=r.id,
            status=r.status,
            assignments=[
                AssignmentRead(
                    job_id=a.job_id,
                    technician_id=a.technician_id,
                    scheduled_start=a.scheduled_start,
                    travel_minutes=a.travel_minutes,
                    distance_km=a.distance_km,
                    previous_job_id=a.previous_job_id,
                )
                for a in r.assignments
            ],
            report=RunReportRead.from_domain(r.report) if r.report else None,
            error=r.error,
            created_at=r.created_at,
        )


class RunJob(BaseModel):
    """What the runs page says about a job a run mentions."""

    id: UUID
    title: str
    window_start: datetime | None
    window_end: datetime | None

    @classmethod
    def from_domain(cls, j: Job) -> "RunJob":
        return cls(
            id=j.id,
            title=j.title,
            window_start=j.window.start if j.window else None,
            window_end=j.window.end if j.window else None,
        )


class _FromDomain(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ReportTotalsRead(_FromDomain):
    jobs: int
    completed: int  # the work is done
    incomplete: dict[VisitOutcome, int]  # visits that ended without that, by why
    booked: int  # assigned, en route or on site
    waiting: int
    cancelled: int


class ReportLineRead(_FromDomain):
    """`key` is the technician's id, the skill, or the customer's id (`name:<typed>`
    without a record). `name` is null for a technician no longer on the roster."""

    key: str
    name: str | None
    jobs: int
    completed: int
    incomplete: int  # visits that ended with the work not done
    ahead: int  # waiting or booked
    done_minutes: int  # planned minutes of the jobs completed


class JobReportRead(BaseModel):
    """A period's jobs, counted. The days are null when it covers everything."""

    first_day: date | None
    last_day: date | None
    totals: ReportTotalsRead
    technicians: list[ReportLineRead]
    skills: list[ReportLineRead]
    customers: list[ReportLineRead]  # those with the most jobs

    @classmethod
    def from_domain(cls, r: JobReport) -> "JobReportRead":
        def lines(of: list[ReportLine]) -> list[ReportLineRead]:
            return [ReportLineRead.model_validate(line) for line in of]

        return cls(
            first_day=r.span.first,
            last_day=r.span.last,
            totals=ReportTotalsRead.model_validate(r.totals),
            technicians=lines(r.technicians),
            skills=lines(r.skills),
            customers=lines(r.customers),
        )


class ReportRowRead(_FromDomain):
    day: date
    title: str
    skill: str
    priority: Priority
    status: JobStatus
    outcome: VisitOutcome | None  # completed, but the work is not done: why
    technician: str | None
    customer_name: str | None
    customer_phone: str | None
    address: str | None
    duration_min: int


class LoginRequest(RequestModel):
    email: Annotated[str, Field(min_length=3, max_length=254)]
    password: Annotated[str, Field(min_length=1, max_length=200)]


NewPassword = Annotated[str, Field(min_length=MIN_PASSWORD, max_length=200)]


class TechnicianLoginSet(RequestModel):
    email: Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
    password: NewPassword


class TechnicianLoginRead(BaseModel):
    """`email` is null while the technician has no sign-in."""

    email: str | None


class PasswordChange(RequestModel):
    current_password: Annotated[str, Field(min_length=1, max_length=200)]
    new_password: NewPassword


class DemoStatus(BaseModel):
    demo: bool


class AccountRead(BaseModel):
    """The signed-in caller. `id`/`email` are null for the API key."""

    id: UUID | None
    email: str | None
    name: str
    role: Role
    technician_id: UUID | None

    @classmethod
    def from_account(cls, account: Account | None, role: Role) -> "AccountRead":
        if account is None:
            return cls(id=None, email=None, name="API key", role=role, technician_id=None)
        return cls(
            id=account.id,
            email=account.email,
            name=account.name,
            role=account.role,
            technician_id=account.technician_id,
        )
