"""When a technician can do a job: inside their shift, inside the customer's arrival
window, and clear of their other jobs once the drive between them is counted.

Pure functions over domain objects. Shifts are wall-clock times in the operating
timezone (one city per deployment); every stored moment is timezone-aware.
"""

from __future__ import annotations

import math
from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from .exceptions import ScheduleConflict
from .geo import travel_minutes

if TYPE_CHECKING:
    from .models import Job, Technician

OPERATING_TZ = ZoneInfo("Europe/Istanbul")
SLOT = timedelta(minutes=5)  # start times are offered on this grid
SEARCH_DAYS = 7  # how far ahead a job without an arrival window may be placed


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
    shift_start, shift_end = shift_bounds(technician, local_day(start))
    if start < shift_start or end > shift_end:
        raise ScheduleConflict(
            f"{technician.name}'s shift is {local_clock(shift_start)}–{local_clock(shift_end)}; "
            f"{local_clock(start)}–{local_clock(end)} does not fit"
        )
    for other in booked:
        other_start, other_end = other.scheduled_start, other.scheduled_end
        if other.id == job.id or other_start is None or other_end is None:
            continue
        if (
            end + drive_time(job, other) <= other_start
            or other_end + drive_time(other, job) <= start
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

    Only two kinds of moment can be the earliest feasible start: the lower bound
    itself (now, shift start, window start), or the moment the technician can
    arrive after one of their booked jobs. Every other constraint only caps the
    start from above, so trying those candidates in order is exhaustive.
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
        candidates = {lower}
        for other in booked:
            if other.id == job.id or other.scheduled_end is None:
                continue
            after_other = round_to_slot(other.scheduled_end + drive_time(other, job), up=True)
            if after_other > lower and local_day(after_other) == day:
                candidates.add(after_other)
        for candidate in sorted(candidates):
            try:
                check_fit(technician, job, candidate, booked)
            except ScheduleConflict:
                continue
            return candidate.astimezone(UTC)
        day += timedelta(days=1)
    return None
