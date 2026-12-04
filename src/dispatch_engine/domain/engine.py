"""Assignment strategy: greedy for one job, OR-Tools matching for a batch."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from uuid import UUID

from .exceptions import InvalidTransition, NoAvailableTechnician
from .models import Assignment, Job, JobStatus, Technician
from .optimizer import solve_assignments
from .scheduling import earliest_start

Booked = Mapping[UUID, Sequence[Job]]  # technician id -> that technician's open jobs

_NO_DEADLINE = datetime.max.replace(tzinfo=UTC)


def _urgency(job: Job) -> tuple[int, datetime, datetime]:
    """Most urgent first: priority, then the arrival window that closes soonest."""
    deadline = job.window.end if job.window is not None else _NO_DEADLINE
    return (-job.priority.rank, deadline, job.created_at)


class DispatchEngine:
    """dispatch() is greedy (the technician who can get there first) and cheap
    enough for a request handler; dispatch_all() matches a whole batch with the
    min-cost-flow model in optimizer.py and runs in the background worker.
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
    ) -> list[Assignment]:
        """Place as many pending jobs as possible, most urgent first; skip the rest.

        Runs in the background worker, not a request handler, so unlike
        dispatch() it never raises for an unplaceable job — one bad job must not
        sink the rest of the run. The matching is order-independent: a job never
        loses its only technician to an earlier job that had another option.
        """
        technicians = list(technicians)
        schedule = {t.id: list(booked.get(t.id, ())) for t in technicians}
        pending = sorted((j for j in jobs if j.status is JobStatus.PENDING), key=_urgency)

        def has_a_slot(job: Job, t: Technician) -> bool:
            return (
                t.can_take(job) and earliest_start(t, job, schedule[t.id], not_before) is not None
            )

        matching = solve_assignments(pending, technicians, has_a_slot)

        assignments = []
        for job in pending:
            matched = matching.get(job.id)
            if matched is None:
                continue
            # The matched technician's day may have filled up with jobs placed
            # before this one; then anyone else who still has room will do.
            placed = self._place(job, [matched], schedule, not_before) or self._place(
                job, technicians, schedule, not_before
            )
            if placed is not None:
                chosen, start = placed
                schedule[chosen.id].append(job)
                assignments.append(Assignment(job.id, chosen.id, start))
        return assignments

    @staticmethod
    def _place(
        job: Job, technicians: Iterable[Technician], booked: Booked, not_before: datetime
    ) -> tuple[Technician, datetime] | None:
        """Give the job to whoever can start it first (least loaded on a tie)."""
        options = []
        for t in technicians:
            if not t.can_take(job):
                continue
            start = earliest_start(t, job, booked.get(t.id, ()), not_before)
            if start is not None:
                options.append((start, t.load, t))
        if not options:
            return None
        start, _, chosen = min(options, key=lambda o: (o[0], o[1]))
        chosen.take(job, start, booked.get(chosen.id, ()), not_before)
        return chosen, start
