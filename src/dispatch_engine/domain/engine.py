"""Assignment strategy: greedy for one job, a routing solver for a batch."""

import copy
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from .exceptions import DomainError, InvalidTransition, NoAvailableTechnician
from .explain import RunReport, explain_unplaced, legs_of
from .models import Assignment, Job, JobStatus, Technician
from .optimizer import DAY_SOLVE_SECONDS, plan_day
from .scheduling import SEARCH_DAYS, earliest_start, local_day

Booked = Mapping[UUID, Sequence[Job]]  # technician id -> that technician's open jobs

_NO_DEADLINE = datetime.max.replace(tzinfo=UTC)

# How one-at-a-time assignment ranks the technicians who can take a job; lowest wins.
Rank = Callable[[Job, Technician, datetime, Sequence[Job]], tuple[float | datetime, ...]]


def _first_to_start(
    job: Job, technician: Technician, start: datetime, booked: Sequence[Job]
) -> tuple[float | datetime, ...]:
    return (start, technician.load)


def _nearest(
    job: Job, technician: Technician, start: datetime, booked: Sequence[Job]
) -> tuple[float | datetime, ...]:
    """Shortest drive from wherever they would be coming from, then the earliest."""
    visit = copy.copy(job)
    visit.scheduled_start = start
    leg = legs_of([technician], {technician.id: [*booked, visit]})[job.id]
    return (leg.distance_km, start, technician.load)


def _urgency(job: Job) -> tuple[int, datetime, datetime]:
    """Most urgent first: priority, then the arrival window that closes soonest."""
    deadline = job.window.end if job.window is not None else _NO_DEADLINE
    return (-job.priority.rank, deadline, job.created_at)


def _may_happen_on(job: Job, day: date, not_before: datetime) -> bool:
    if job.window is None:
        return True
    return job.window.end >= not_before and local_day(job.window.start) <= day <= local_day(
        job.window.end
    )


@dataclass(frozen=True)
class Plan:
    assignments: list[Assignment]
    report: RunReport


class DispatchEngine:
    """dispatch() is greedy (the technician who can get there first) and cheap
    enough for a request handler; dispatch_all() plans a whole batch with the
    routing model in optimizer.py and runs in the background worker.
    """

    def dispatch(
        self, job: Job, technicians: Iterable[Technician], booked: Booked, not_before: datetime
    ) -> Technician:
        if job.status is not JobStatus.PENDING:
            raise InvalidTransition(f"job {job.id} is {job.status}, cannot dispatch")
        placed = self._place(job, technicians, booked, not_before)
        if placed is None:
            raise NoAvailableTechnician(f"no technician available for skill '{job.skill}'")
        return placed[0]

    def dispatch_all(
        self,
        jobs: Iterable[Job],
        technicians: Iterable[Technician],
        booked: Booked,
        not_before: datetime,
        solve_seconds: float = DAY_SOLVE_SECONDS,
    ) -> Plan:
        """Place as many pending jobs as possible, most urgent first, with the least
        driving; explain every job left over; measure on the same input what sending
        the nearest technician, one job at a time, would have done. A job waiting for
        a part is left where it is, and explained like the rest.

        Day by day from `not_before`: a job with an arrival window is planned on
        its window's day, one without on the first day it fits. Never raises for
        an unplaceable job — one bad job must not sink the rest of the run.
        """
        technicians = list(technicians)
        pending = sorted((j for j in jobs if j.status is JobStatus.PENDING), key=_urgency)
        ready = [j for j in pending if j.can_be_planned]
        baseline = self._nearest_baseline(ready, technicians, booked, not_before)

        schedule = {t.id: list(booked.get(t.id, ())) for t in technicians}
        placed: list[tuple[Job, Technician]] = []
        first_day = local_day(not_before)
        for offset in range(SEARCH_DAYS):
            day = first_day + timedelta(days=offset)
            candidates = [
                j for j in ready if j.can_be_planned and _may_happen_on(j, day, not_before)
            ]
            if not candidates:
                continue
            visits = plan_day(day, candidates, technicians, schedule, not_before, solve_seconds)
            for visit in sorted(visits, key=lambda v: v.start):
                try:  # the model and the booking rules must agree; check_fit has the last word
                    visit.technician.take(
                        visit.job, visit.start, schedule[visit.technician.id], not_before
                    )
                except DomainError:
                    continue
                schedule[visit.technician.id].append(visit.job)
                placed.append((visit.job, visit.technician))

        legs = legs_of(technicians, schedule)
        assignments = [
            Assignment(
                job.id,
                t.id,
                job.scheduled_start,
                legs[job.id].travel_minutes,
                legs[job.id].distance_km,
                legs[job.id].previous_job_id,
            )
            for job, t in sorted(placed, key=lambda p: p[0].scheduled_start or _NO_DEADLINE)
        ]
        report = RunReport(
            considered=len(pending),
            drive_minutes=sum(a.travel_minutes for a in assignments),
            drive_km=round(sum(a.distance_km for a in assignments), 1),
            baseline_placed=baseline[0],
            baseline_drive_minutes=baseline[1],
            baseline_drive_km=baseline[2],
            unplaced=[
                explain_unplaced(j, technicians, schedule, not_before)
                for j in pending
                if j.status is JobStatus.PENDING
            ],
        )
        return Plan(assignments, report)

    def _nearest_baseline(
        self,
        ready: list[Job],
        technicians: list[Technician],
        booked: Booked,
        not_before: datetime,
    ) -> tuple[int, int, float]:
        """What a dispatcher working by hand would have done with the same input:
        most urgent job first, each to the nearest technician who can take it.
        (jobs placed, drive minutes, drive km). Works on copies."""
        jobs, crew, schedule = copy.deepcopy(
            (ready, technicians, {t.id: list(booked.get(t.id, ())) for t in technicians})
        )
        placed = []
        for job in jobs:
            result = self._place(job, crew, schedule, not_before, rank=_nearest)
            if result is not None:
                schedule[result[0].id].append(job)
                placed.append(job.id)
        legs = legs_of(crew, schedule)
        minutes = sum(legs[i].travel_minutes for i in placed)
        return len(placed), minutes, round(sum(legs[i].distance_km for i in placed), 1)

    @staticmethod
    def _place(
        job: Job,
        technicians: Iterable[Technician],
        booked: Booked,
        not_before: datetime,
        rank: Rank = _first_to_start,
    ) -> tuple[Technician, datetime] | None:
        """Give the job to the best-ranked technician who can take it. The default
        is whoever can start it first (least loaded on a tie)."""
        options = []
        for t in technicians:
            if not t.can_take(job):
                continue
            start = earliest_start(t, job, booked.get(t.id, ()), not_before)
            if start is not None:
                options.append((rank(job, t, start, booked.get(t.id, ())), start, t))
        if not options:
            return None
        _, start, chosen = min(options, key=lambda o: o[0])
        chosen.take(job, start, booked.get(chosen.id, ()), not_before)
        return chosen, start
