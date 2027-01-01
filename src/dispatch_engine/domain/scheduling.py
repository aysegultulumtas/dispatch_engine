"""When a technician can do a job: inside their shift, outside their time off, inside
the customer's arrival window, and clear of their other jobs once the drive between them
is counted.

Pure functions over domain objects. Shifts and breaks are wall-clock times in the
operating timezone (one city per deployment); every stored moment is timezone-aware.
"""

from __future__ import annotations

import math
from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from .exceptions import OnBreak, OnLeave, ScheduleConflict
from .geo import travel_minutes

if TYPE_CHECKING:
    from .models import Job, Technician

OPERATING_TZ = ZoneInfo("Europe/Istanbul")
SLOT = timedelta(minutes=5)  # start times are offered on this grid
SEARCH_DAYS = 7  # how far ahead a job without an arrival window may be placed

Stretch = tuple[datetime, datetime]  # from the first moment up to the second


def local_day(moment: datetime) -> date:
    return moment.astimezone(OPERATING_TZ).date()


def local_clock(moment: datetime) -> str:
    return moment.astimezone(OPERATING_TZ).strftime("%H:%M")


def add_months(day: date, months: int) -> date:
    """The same day `months` later; the 31st becomes the target month's last day."""
    year, month = divmod(day.month - 1 + months, 12)
    year, month = day.year + year, month + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Local midnight to the next local midnight, as aware datetimes."""
    start = datetime.combine(day, datetime.min.time(), OPERATING_TZ)
    return start, datetime.combine(day + timedelta(days=1), datetime.min.time(), OPERATING_TZ)


def shift_bounds(technician: Technician, day: date) -> tuple[datetime, datetime]:
    return (
        datetime.combine(day, technician.shift_start, OPERATING_TZ),
        datetime.combine(day, technician.shift_end, OPERATING_TZ),
    )


def leave_on(technician: Technician, day: date) -> list[Stretch]:
    """When they are on leave that day; on their weekly day off, all of it."""
    opens, closes = day_bounds(day)
    if day.isoweekday() in technician.days_off:
        return [(opens, closes)]
    return [
        (max(leave.start, opens), min(leave.end, closes))
        for leave in technician.leaves
        if leave.start < closes and leave.end > opens
    ]


def break_on(technician: Technician, day: date) -> Stretch | None:
    if technician.break_start is None or technician.break_end is None:
        return None
    return (
        datetime.combine(day, technician.break_start, OPERATING_TZ),
        datetime.combine(day, technician.break_end, OPERATING_TZ),
    )


def time_off(technician: Technician, day: date) -> list[Stretch]:
    """Every stretch of that day they do not work, leave and break alike: in order, and
    two that meet are one."""
    pause = break_on(technician, day)
    merged: list[Stretch] = []
    for since, until in sorted([*leave_on(technician, day), *([pause] if pause else [])]):
        if merged and since <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], until))
        else:
            merged.append((since, until))
    return merged


def at_work(technician: Technician, day: date) -> bool:
    """Whether time off leaves anything of their shift that day."""
    shift_start, shift_end = shift_bounds(technician, day)
    return not any(
        since <= shift_start and until >= shift_end for since, until in time_off(technician, day)
    )


def round_to_slot(moment: datetime, up: bool) -> datetime:
    step = SLOT.total_seconds()
    slots = moment.timestamp() / step
    return datetime.fromtimestamp((math.ceil(slots) if up else math.floor(slots)) * step, UTC)


def drive_time(origin: Job, destination: Job) -> timedelta:
    return timedelta(minutes=travel_minutes(origin.location, destination.location))


def booked_by_technician(jobs: Iterable[Job]) -> dict[UUID, list[Job]]:
    """Open jobs grouped by the technician holding them."""
    booked: dict[UUID, list[Job]] = defaultdict(list)
    for job in jobs:
        if job.is_open and job.technician_id is not None:
            booked[job.technician_id].append(job)
    return booked


def _reaches(left_at: datetime, drive: timedelta, by: datetime, off: Sequence[Stretch]) -> bool:
    """Whether the drive is done by then. Time off on the way is waited out, not driven
    through: the way to the next job is work, a break is not (İş Kanunu 66 and 68)."""
    arrival = left_at + drive
    for since, until in off:
        if arrival <= by and left_at < until and since < by:
            arrival += min(by, until) - max(left_at, since)
    return arrival <= by


def _arrivals(left_at: datetime, drive: timedelta, off: Sequence[Stretch]) -> Iterator[datetime]:
    """The soonest that drive can be done: straight through, then past each stretch off
    still ahead."""
    arrival = left_at + drive
    yield arrival
    for since, until in off:
        if until > left_at:
            arrival = max(until, arrival + (until - max(left_at, since)))
            yield arrival


def check_fit(
    technician: Technician,
    job: Job,
    start: datetime,
    booked: Sequence[Job],
    not_before: datetime | None = None,
) -> None:
    """Raise ScheduleConflict unless `job` can start at `start` for `technician`."""
    end = start + job.duration
    if not_before is not None and start < round_to_slot(not_before, up=False):
        raise ScheduleConflict(f"{local_clock(start)} is in the past")
    if job.window is not None and not job.window.contains(start):
        raise ScheduleConflict(
            f"'{job.title}' must start between {local_clock(job.window.start)} "
            f"and {local_clock(job.window.end)}"
        )
    day = local_day(start)
    if any(start < until and end > since for since, until in leave_on(technician, day)):
        raise OnLeave(f"{technician.name} is on leave then")
    shift_start, shift_end = shift_bounds(technician, day)
    if start < shift_start or end > shift_end:
        raise ScheduleConflict(
            f"{technician.name}'s shift is {local_clock(shift_start)}–{local_clock(shift_end)}; "
            f"{local_clock(start)}–{local_clock(end)} does not fit"
        )
    pause = break_on(technician, day)
    if pause and start < pause[1] and end > pause[0]:
        raise OnBreak(
            f"{technician.name} has a break {local_clock(pause[0])}–{local_clock(pause[1])}; "
            f"{local_clock(start)}–{local_clock(end)} does not fit"
        )
    off = time_off(technician, day)
    for other in booked:
        other_start, other_end = other.scheduled_start, other.scheduled_end
        if other.id == job.id or other_start is None or other_end is None:
            continue
        if _reaches(end, drive_time(job, other), other_start, off) or _reaches(
            other_end, drive_time(other, job), start, off
        ):
            continue
        raise ScheduleConflict(
            f"{technician.name} is busy with '{other.title}' "
            f"{local_clock(other_start)}–{local_clock(other_end)} (drive time included)"
        )


def earliest_start(
    technician: Technician, job: Job, booked: Sequence[Job], not_before: datetime
) -> datetime | None:
    """The first slot-aligned start at which check_fit passes, or None.

    Only three kinds of moment can be the earliest feasible start: the lower bound
    itself (now, shift start, window start), the end of a stretch off, or the moment
    the technician can arrive after one of their booked jobs. Every other constraint
    only caps the start from above, so trying those candidates in order is exhaustive.
    """
    floor = round_to_slot(not_before, up=True)
    if job.window is not None:
        floor = max(floor, round_to_slot(job.window.start, up=True))
        first, last = local_day(floor), local_day(job.window.end)
    else:
        first = local_day(floor)
        last = first + timedelta(days=SEARCH_DAYS - 1)

    day = first
    while day <= last:
        lower = max(floor, shift_bounds(technician, day)[0])
        off = time_off(technician, day)
        later = [until for _, until in off]
        for other in booked:
            if other.id != job.id and other.scheduled_end is not None:
                later += _arrivals(other.scheduled_end, drive_time(other, job), off)
        slots = (round_to_slot(moment, up=True) for moment in later)
        candidates = {lower, *(s for s in slots if s > lower and local_day(s) == day)}
        for candidate in sorted(candidates):
            try:
                check_fit(technician, job, candidate, booked)
            except ScheduleConflict:
                continue
            return candidate.astimezone(UTC)
        day += timedelta(days=1)
    return None


def misfits(technician: Technician, jobs: Iterable[Job]) -> list[tuple[Job, ScheduleConflict]]:
    """Which of the jobs booked on them do not fit their hours, and why. In start order,
    each next to those before it that do: of two now too close, the later one is out."""
    fitting: list[Job] = []
    out: list[tuple[Job, ScheduleConflict]] = []
    timed = [(job.scheduled_start, job) for job in jobs if job.scheduled_start is not None]
    for start, job in sorted(timed, key=lambda pair: pair[0]):
        try:
            check_fit(technician, job, start, fitting)
        except ScheduleConflict as conflict:
            out.append((job, conflict))
        else:
            fitting.append(job)
    return out
