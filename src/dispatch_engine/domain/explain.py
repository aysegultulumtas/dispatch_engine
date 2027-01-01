"""Why a batch run did what it did, in terms a dispatcher can act on.

Every job a run looked at and did not place gets one reason, checked in the
order a dispatcher would ask: is its part here, is anyone able to do this at all, is it
already too late, is everyone who could do it full, is whoever could do it on leave,
does anyone even work then, and only then "the day is booked up" with the
bookings that took the time. These are deterministic checks against the final
schedule, not a guess about what the solver was thinking, so the same run always
explains itself the same way.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from .geo import distance_km, travel_minutes
from .models import Job, Technician
from .scheduling import earliest_start, local_clock, local_day


@dataclass(frozen=True)
class Leg:
    """How a technician reaches a job: from home, or from their previous job that day."""

    travel_minutes: int
    distance_km: float
    previous_job_id: UUID | None


def legs_of(
    technicians: Sequence[Technician], booked: Mapping[UUID, Sequence[Job]]
) -> dict[UUID, Leg]:
    """Every booked job's leg, in start order per technician and day. One definition
    for every plan, so the optimizer and the baseline are measured alike."""
    legs: dict[UUID, Leg] = {}
    for t in technicians:
        timed = sorted(
            ((j.scheduled_start, j) for j in booked.get(t.id, ()) if j.scheduled_start),
            key=lambda pair: pair[0],
        )
        previous: tuple[datetime, Job] | None = None
        for start, job in timed:
            if previous is not None and local_day(previous[0]) != local_day(start):
                previous = None  # a new day starts from home
            origin = previous[1].location if previous is not None else t.home
            km = distance_km(origin, job.location) if origin and job.location else 0.0
            legs[job.id] = Leg(
                travel_minutes(origin, job.location),
                round(km, 2),
                previous[1].id if previous is not None else None,
            )
            previous = (start, job)
    return legs


class UnplacedReason(StrEnum):
    AWAITING_PARTS = "awaiting_parts"
    NO_SKILL = "no_skill"
    WINDOW_PASSED = "window_passed"
    AT_CAPACITY = "at_capacity"
    ON_LEAVE = "on_leave"
    OUTSIDE_SHIFTS = "outside_shifts"
    FULLY_BOOKED = "fully_booked"
    NOT_FITTED = "not_fitted"  # free time exists on paper, but not with the drives around it
    CHANGED_DURING_RUN = "changed_during_run"


@dataclass(frozen=True)
class Unplaced:
    job_id: UUID
    reason: UnplacedReason
    detail: str
    blocking_job_ids: tuple[UUID, ...] = ()  # for FULLY_BOOKED: what holds that time


@dataclass(frozen=True)
class RunReport:
    """The run's outcome next to the by-hand baseline on the very same jobs."""

    considered: int
    drive_minutes: int  # to reach the jobs this run placed
    drive_km: float
    baseline_placed: int  # one job at a time, most urgent first, to the nearest
    baseline_drive_minutes: int
    baseline_drive_km: float
    unplaced: list[Unplaced] = field(default_factory=list)


def explain_unplaced(
    job: Job,
    technicians: Sequence[Technician],
    booked: Mapping[UUID, Sequence[Job]],
    not_before: datetime,
) -> Unplaced:
    if job.awaiting_parts:
        return Unplaced(
            job.id,
            UnplacedReason.AWAITING_PARTS,
            "It is waiting for a part. A run can book it once the office says the part is here.",
        )
    skilled = [t for t in technicians if t.active and job.skill in t.skills]
    if not skilled:
        return Unplaced(
            job.id, UnplacedReason.NO_SKILL, f"No active technician has the “{job.skill}” skill."
        )
    if job.window is not None and job.window.end < not_before:
        return Unplaced(
            job.id,
            UnplacedReason.WINDOW_PASSED,
            f"The arrival window closed at {local_clock(job.window.end)}.",
        )
    working = [t for t in skilled if earliest_start(t, job, [], not_before) is not None]
    if not any(t.has_capacity() for t in working or skilled):
        return Unplaced(
            job.id,
            UnplacedReason.AT_CAPACITY,
            f"Every {job.skill} technician already holds their maximum of open jobs.",
        )
    if not working:
        when = (
            f"{local_clock(job.window.start)}–{local_clock(job.window.end)}"
            if job.window
            else "the next days"
        )
        away = [
            t.name
            for t in skilled
            if earliest_start(replace(t, leaves=[], days_off=frozenset()), job, [], not_before)
        ]
        if away:
            return Unplaced(
                job.id,
                UnplacedReason.ON_LEAVE,
                f"{' and '.join(away)} {'is' if len(away) == 1 else 'are'} on leave during "
                f"{when}, and no other {job.skill} technician works then.",
            )
        return Unplaced(
            job.id,
            UnplacedReason.OUTSIDE_SHIFTS,
            f"No {job.skill} technician works long enough during {when} for a "
            f"{job.duration_min}-minute job.",
        )
    blockers = tuple(
        other.id
        for t in working
        for other in booked.get(t.id, ())
        if job.window is None
        or (
            other.scheduled_start is not None
            and other.scheduled_end is not None
            and other.scheduled_start < job.window.end
            and other.scheduled_end > job.window.start
        )
    )
    when = (
        f"{local_clock(job.window.start)}–{local_clock(job.window.end)}"
        if job.window
        else "the coming days"
    )
    if not blockers:
        return Unplaced(
            job.id,
            UnplacedReason.NOT_FITTED,
            f"No booking holds {when}, but the job did not fit the {job.skill} routes once "
            "drive times are counted; place it by hand if it cannot wait.",
        )
    return Unplaced(
        job.id,
        UnplacedReason.FULLY_BOOKED,
        f"All {len(working)} {job.skill} technician{'s' if len(working) != 1 else ''} at work are "
        f"booked through {when} "
        f"({len(blockers)} job{'s' if len(blockers) != 1 else ''} already there).",
        blockers,
    )
