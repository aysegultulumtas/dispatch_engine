"""What the office reads about many records at once: the report of a period, what
is owed and collected, how much work a customer has.

The shapes are here, and what a period and a total mean. The counting itself is
the repository's: with years of jobs it has to happen where the rows are, not
after fetching them all."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta

from .models import OPEN_STATUSES, JobStatus, PaymentMethod, Priority

BUSIEST_CUSTOMERS = 8  # how many the report names


@dataclass(frozen=True)
class Span:
    """Whole days in the operating timezone, both ends included; None is open."""

    first: date | None = None
    last: date | None = None


def last_days(count: int, latest_work: date | None, today: date) -> Span:
    """The last `count` days, ending on the latest day with work (or today, if
    later): a demo day that is tomorrow still shows."""
    last = max(today, latest_work or today)
    return Span(last - timedelta(days=count - 1), last)


@dataclass(frozen=True)
class ReportTotals:
    jobs: int
    completed: int
    booked: int  # with a technician: assigned, en route or on site
    waiting: int
    cancelled: int

    @classmethod
    def of(cls, by_status: Mapping[JobStatus, int]) -> ReportTotals:
        return cls(
            jobs=sum(by_status.values()),
            completed=by_status.get(JobStatus.COMPLETED, 0),
            booked=sum(by_status.get(status, 0) for status in OPEN_STATUSES),
            waiting=by_status.get(JobStatus.PENDING, 0),
            cancelled=by_status.get(JobStatus.CANCELLED, 0),
        )


@dataclass(frozen=True)
class ReportLine:
    """The jobs of one technician, skill or customer."""

    key: str
    name: str | None  # None: a technician off the roster, a customer no job names
    jobs: int = 0
    completed: int = 0
    ahead: int = 0  # waiting or booked
    done_minutes: int = 0  # planned minutes of the jobs completed


@dataclass(frozen=True)
class JobReport:
    span: Span
    totals: ReportTotals
    technicians: list[ReportLine]  # the whole roster, and anyone removed who has jobs in it
    skills: list[ReportLine]
    customers: list[ReportLine]  # the busiest, by record or else by the name typed


@dataclass(frozen=True)
class ReportRow:
    """One job as the report's spreadsheet lists it."""

    day: date
    title: str
    skill: str
    priority: Priority
    status: JobStatus
    technician: str | None
    customer_name: str | None
    customer_phone: str | None
    address: str | None
    duration_min: int


@dataclass(frozen=True)
class MoneySummary:
    owed_kurus: int
    owed_jobs: int
    collected: Mapping[PaymentMethod, int]  # every method, zero included


@dataclass(frozen=True)
class CustomerTally:
    jobs: int = 0
    unfinished: int = 0
    devices: int = 0
