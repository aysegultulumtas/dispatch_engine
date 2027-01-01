"""SQLAlchemy row models. Storage shape only — domain rules never live here."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    SmallInteger,
    String,
    Time,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


class TimestampedRow:
    """created_at drives keyset pagination (see api/pagination.py); updated_at
    drives the maintenance sweep's staleness checks (see worker/maintenance.py)."""

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TechnicianRow(TimestampedRow, Base):
    __tablename__ = "technicians"
    __table_args__ = (
        CheckConstraint("(home_lat IS NULL) = (home_lng IS NULL)", name="home_lat_lng_together"),
        CheckConstraint("shift_end > shift_start", name="shift_ends_after_start"),
        CheckConstraint(
            "(break_start IS NULL) = (break_end IS NULL) AND (break_start IS NULL OR "
            "(break_start >= shift_start AND break_end > break_start AND break_end <= shift_end))",
            name="break_is_inside_shift",
        ),
        CheckConstraint("days_off <@ '{1,2,3,4,5,6,7}'", name="days_off_are_weekdays"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100))
    max_jobs: Mapped[int]
    skills: Mapped[list[str]] = mapped_column(ARRAY(String))
    home_lat: Mapped[float | None]
    home_lng: Mapped[float | None]
    shift_start: Mapped[time] = mapped_column(Time, server_default=text("'08:00'"))
    shift_end: Mapped[time] = mapped_column(Time, server_default=text("'17:00'"))
    break_start: Mapped[time | None] = mapped_column(Time)
    break_end: Mapped[time | None] = mapped_column(Time)
    days_off: Mapped[list[int]] = mapped_column(ARRAY(SmallInteger), server_default=text("'{}'"))
    active: Mapped[bool] = mapped_column(server_default=text("true"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    jobs: Mapped[list[JobRow]] = relationship(back_populates="technician")
    leaves: Mapped[list[LeaveRow]] = relationship(order_by="LeaveRow.starts_at")


class LeaveRow(TimestampedRow, Base):
    """When a technician is away, never why (see domain Leave)."""

    __tablename__ = "technician_leaves"
    __table_args__ = (CheckConstraint("ends_at > starts_at", name="leave_ends_after_start"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    technician_id: Mapped[UUID] = mapped_column(ForeignKey("technicians.id"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CustomerRow(TimestampedRow, Base):
    __tablename__ = "customers"
    __table_args__ = (CheckConstraint("(lat IS NULL) = (lng IS NULL)", name="lat_lng_together"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(30))
    address: Mapped[str | None] = mapped_column(String(200))
    lat: Mapped[float | None]
    lng: Mapped[float | None]
    notes: Mapped[str | None] = mapped_column(String(1000))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeviceRow(TimestampedRow, Base):
    __tablename__ = "devices"
    __table_args__ = (
        CheckConstraint("interval_months IS NULL OR interval_months > 0", name="interval_positive"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("customers.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    skill: Mapped[str] = mapped_column(String(100))
    serial_number: Mapped[str | None] = mapped_column(String(60))
    warranty_until: Mapped[date | None] = mapped_column(Date)
    interval_months: Mapped[int | None]
    last_maintenance_on: Mapped[date | None] = mapped_column(Date)
    next_due_on: Mapped[date | None] = mapped_column(Date, index=True)
    notes: Mapped[str | None] = mapped_column(String(500))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ServiceTypeRow(TimestampedRow, Base):
    __tablename__ = "service_types"
    __table_args__ = (
        CheckConstraint("duration_min > 0", name="duration_positive"),
        CheckConstraint("fee_kurus IS NULL OR fee_kurus >= 0", name="fee_not_negative"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100))
    skill: Mapped[str] = mapped_column(String(100))
    duration_min: Mapped[int]
    fee_kurus: Mapped[int | None]
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobRow(TimestampedRow, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint("(lat IS NULL) = (lng IS NULL)", name="lat_lng_together"),
        CheckConstraint(
            "(window_start IS NULL) = (window_end IS NULL) "
            "AND (window_start IS NULL OR window_end > window_start)",
            name="window_is_valid",
        ),
        CheckConstraint("duration_min > 0", name="duration_positive"),
        CheckConstraint("fee_kurus IS NULL OR fee_kurus >= 0", name="fee_not_negative"),
        # Never more collected than is charged, whatever writes the row.
        CheckConstraint(
            "paid_kurus >= 0 AND paid_kurus <= COALESCE(fee_kurus, 0)", name="paid_within_fee"
        ),
        CheckConstraint(
            "quoted_fee_kurus IS NULL OR quoted_fee_kurus >= 0", name="quote_not_negative"
        ),
        CheckConstraint(
            "outcome IS NULL OR status = 'completed'", name="outcome_of_a_completed_job"
        ),
        CheckConstraint(
            "(follows_job_id IS NULL) = (follows_outcome IS NULL)",
            name="follows_job_and_outcome_together",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    title: Mapped[str] = mapped_column(String(200))
    skill: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), index=True)
    priority: Mapped[str] = mapped_column(String(10), server_default=text("'normal'"))
    duration_min: Mapped[int] = mapped_column(server_default=text("60"))
    window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lat: Mapped[float | None]
    lng: Mapped[float | None]
    address: Mapped[str | None] = mapped_column(String(200))
    customer_id: Mapped[UUID | None] = mapped_column(ForeignKey("customers.id"), index=True)
    customer_name: Mapped[str | None] = mapped_column(String(100))
    customer_phone: Mapped[str | None] = mapped_column(String(30))
    notes: Mapped[str | None] = mapped_column(String(1000))
    device_id: Mapped[UUID | None] = mapped_column(ForeignKey("devices.id"), index=True)
    device_label: Mapped[str | None] = mapped_column(String(170))  # name · serial number
    maintenance: Mapped[bool] = mapped_column(server_default=text("false"))
    quoted_fee_kurus: Mapped[int | None]
    awaiting_parts: Mapped[bool] = mapped_column(server_default=text("false"))
    follows_job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id"), index=True)
    follows_outcome: Mapped[str | None] = mapped_column(String(20))
    technician_id: Mapped[UUID | None] = mapped_column(ForeignKey("technicians.id"), nullable=True)
    scheduled_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The service slip (domain ServiceReport); work_done NULL means none was filed.
    work_done: Mapped[str | None] = mapped_column(String(2000))
    device: Mapped[str | None] = mapped_column(String(200))
    under_warranty: Mapped[bool] = mapped_column(server_default=text("false"))
    fee_kurus: Mapped[int | None]
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(String(20))  # NULL: done, or not over yet
    paid_kurus: Mapped[int] = mapped_column(server_default=text("0"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    technician: Mapped[TechnicianRow | None] = relationship(back_populates="jobs")


class CompanyRow(Base):
    """The installation's own details, printed on service slips: a single row."""

    __tablename__ = "company"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(100))
    address: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(30))
    email: Mapped[str | None] = mapped_column(String(254))
    slip_note: Mapped[str | None] = mapped_column(String(1500))
    # {"<MessageKind>": "<text>"}: only the messages the firm worded itself.
    messages: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'"))


class PaymentRow(TimestampedRow, Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("amount_kurus > 0", name="amount_positive"),
        CheckConstraint("method IN ('cash', 'card', 'transfer')", name="method_known"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"), index=True)
    amount_kurus: Mapped[int]
    method: Mapped[str] = mapped_column(String(10))
    received_on: Mapped[date] = mapped_column(Date, index=True)
    note: Mapped[str | None] = mapped_column(String(300))
    recorded_by: Mapped[str] = mapped_column(String(100))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobEventRow(Base):
    """Append-only: written when a job is created, changed or noted, never updated.
    `seq` totally orders every change ever made, in commit order (writers take
    PostgresRepository.lock_writes first): it is the live feed's cursor."""

    __tablename__ = "job_events"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20), server_default=text("'status_changed'"))
    from_status: Mapped[str] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20))
    technician_id: Mapped[UUID | None] = mapped_column(ForeignKey("technicians.id"), nullable=True)
    from_technician_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("technicians.id"), nullable=True
    )
    scheduled_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(1000))
    actor: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DispatchRunRow(TimestampedRow, Base):
    __tablename__ = "dispatch_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    status: Mapped[str] = mapped_column(String(20))
    # [{"job_id": "...", "technician_id": "...", "scheduled_start": "<iso>",
    #   "travel_minutes": 12, "distance_km": 4.1, "previous_job_id": "..."}, ...] —
    # strings, since asyncpg's JSON codec serializes neither UUID nor datetime.
    assignments: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # The run's explanation (domain/explain.py RunReport), same string rules.
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class IdempotencyKeyRow(Base):
    """One row per Idempotency-Key header seen. status_code/response_body are
    NULL while the first request is still running (see infra/idempotency.py)."""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int | None]
    response_body: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AccountRow(Base):
    """A person who signs in. A technician account is tied to exactly one Technician."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "(role = 'technician') = (technician_id IS NOT NULL)",
            name="technician_account_has_technician",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(254), unique=True)  # stored lower-case
    name: Mapped[str] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20))
    technician_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("technicians.id", ondelete="CASCADE"), unique=True
    )
    active: Mapped[bool] = mapped_column(server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SessionRow(Base):
    """A signed-in browser. Keyed by the SHA-256 of the cookie token, never the token."""

    __tablename__ = "sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
