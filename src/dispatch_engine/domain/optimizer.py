"""One day's plan as a vehicle routing problem with time windows (OR-Tools).

Each active technician is a vehicle that leaves home at the start of the shift
and must finish the last job by its end. Jobs are visits with a service time
(their duration) and an arrival window; a job may only go to technicians with
its skill (allowed vehicles), and nobody exceeds their cap on open jobs (a
capacity dimension). Jobs already booked that day are fixed to their technician
and start time, so the plan works around them. So is time off: whoever is away all
day is no vehicle, and a break or a few hours' leave is a vehicle break, which no
visit may overlap.

Every new job may be left out, at a penalty that grows 4x per priority level and
dwarfs any amount of driving: the solver first places as many jobs as it can,
most urgent first, and only then minimises drive time. Drive times are the
domain's haversine estimate (geo.py); no map API.

Time feasibility matches check_fit exactly: the drive from home counts toward
the cost (so the nearest technician is preferred) but not toward the clock,
just as a manual booking may start at the shift's first minute. And a vehicle break
takes its own time on top of a drive next to it, as in _reaches.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from .geo import GeoPoint, travel_minutes
from .models import Job, Priority, Technician
from .scheduling import at_work, day_bounds, shift_bounds, time_off

DAY_SOLVE_SECONDS = 2.0  # guided local search always uses its whole budget
_PENALTY = {
    Priority.LOW: 100_000,
    Priority.NORMAL: 400_000,
    Priority.HIGH: 1_600_000,
    Priority.URGENT: 6_400_000,
}
_HORIZON = 24 * 60  # minutes in the day being planned


@dataclass(frozen=True)
class Visit:
    job: Job
    technician: Technician
    start: datetime


def plan_day(
    day: date,
    jobs: Sequence[Job],
    technicians: Sequence[Technician],
    booked: Mapping[UUID, Sequence[Job]],
    not_before: datetime,
    solve_seconds: float = DAY_SOLVE_SECONDS,
) -> list[Visit]:
    """Place what fits of `jobs` on `day` around everyone's existing bookings."""
    origin, day_end = day_bounds(day)

    def minute(moment: datetime) -> int:
        return max(0, min(_HORIZON, int((moment - origin).total_seconds() // 60)))

    vehicles = [
        t
        for t in technicians
        if t.active and at_work(t, day) and shift_bounds(t, day)[1] > max(not_before, origin)
    ]
    if not vehicles or not jobs:
        return []

    pinned: list[tuple[Job, int]] = []  # (job, vehicle) already booked that day
    for v, t in enumerate(vehicles):
        for job in booked.get(t.id, ()):
            if job.scheduled_start is not None and origin <= job.scheduled_start < day_end:
                pinned.append((job, v))
    candidates = [
        job for job in jobs if any(job.skill in t.skills and t.can_take(job) for t in vehicles)
    ]
    if not candidates:
        return []

    n_vehicles = len(vehicles)
    starts = list(range(n_vehicles))
    ends = list(range(n_vehicles, 2 * n_vehicles))
    job_nodes: list[Job] = [job for job, _ in pinned] + candidates
    first_job_node = 2 * n_vehicles
    n_nodes = first_job_node + len(job_nodes)

    def location(node: int) -> GeoPoint | None:
        if node < n_vehicles:
            return vehicles[node].home
        if node < first_job_node:
            return None  # the route's end: wherever the last job was
        return job_nodes[node - first_job_node].location

    def service(node: int) -> int:
        return job_nodes[node - first_job_node].duration_min if node >= first_job_node else 0

    manager = pywrapcp.RoutingIndexManager(n_nodes, n_vehicles, starts, ends)
    routing = pywrapcp.RoutingModel(manager)

    def drive(i: int, j: int) -> int:
        if j < first_job_node:  # to an end node: free
            return 0
        return travel_minutes(location(i), location(j))

    def cost_cb(from_index: int, to_index: int) -> int:
        return drive(manager.IndexToNode(from_index), manager.IndexToNode(to_index))

    def time_cb(from_index: int, to_index: int) -> int:
        i, j = manager.IndexToNode(from_index), manager.IndexToNode(to_index)
        return service(i) + (0 if i < n_vehicles else drive(i, j))

    routing.SetArcCostEvaluatorOfAllVehicles(routing.RegisterTransitCallback(cost_cb))
    time_index = routing.RegisterTransitCallback(time_cb)
    routing.AddDimension(time_index, _HORIZON, _HORIZON, False, "time")
    clock = routing.GetDimensionOrDie("time")

    def demand_cb(from_index: int) -> int:
        return 1 if manager.IndexToNode(from_index) >= first_job_node else 0

    pinned_per_vehicle = [sum(1 for _, v in pinned if v == i) for i in range(n_vehicles)]
    routing.AddDimensionWithVehicleCapacity(
        routing.RegisterUnaryTransitCallback(demand_cb),
        0,
        [
            max(pinned_per_vehicle[i], t.max_jobs - t.load + pinned_per_vehicle[i])
            for i, t in enumerate(vehicles)
        ],
        True,
        "jobs",
    )

    visit_minutes = [service(manager.IndexToNode(i)) for i in range(routing.Size())]
    for v, t in enumerate(vehicles):
        shift_start, shift_end = shift_bounds(t, day)
        clock.CumulVar(routing.Start(v)).SetRange(minute(shift_start), minute(shift_end))
        clock.CumulVar(routing.End(v)).SetRange(minute(shift_start), minute(shift_end))
        pauses = [
            routing.solver().FixedDurationIntervalVar(
                minute(since), minute(since), minute(until) - minute(since), False, "off"
            )
            for since, until in time_off(t, day)
        ]
        if pauses:
            clock.SetBreakIntervalsOfVehicle(pauses, v, visit_minutes)

    earliest = minute(not_before) if not_before > origin else 0
    for k, job in enumerate(job_nodes):
        index = manager.NodeToIndex(first_job_node + k)
        if k < len(pinned):
            fixed = minute(job.scheduled_start)  # type: ignore[arg-type]
            clock.CumulVar(index).SetRange(fixed, fixed)
            routing.VehicleVar(index).SetValues([pinned[k][1]])
            continue
        lo, hi = earliest, _HORIZON
        if job.window is not None:
            lo, hi = max(lo, minute(job.window.start)), min(hi, minute(job.window.end))
        if lo > hi:
            routing.AddDisjunction([index], 0)  # cannot happen today; keep the model feasible
            continue
        clock.CumulVar(index).SetRange(lo, hi)
        allowed = [v for v, t in enumerate(vehicles) if job.skill in t.skills and t.can_take(job)]
        # Allowed vehicles via the vehicle variable (-1 = left out): the dedicated
        # SetAllowedVehiclesForIndex has no working Python binding in this release.
        routing.VehicleVar(index).SetValues([-1, *allowed])
        routing.AddDisjunction([index], _PENALTY[job.priority])

    # Among equally good plans, start every job as early as its window and the
    # route allow, and end each day as early as possible: a packed, readable day.
    for k in range(len(job_nodes)):
        routing.AddVariableMinimizedByFinalizer(
            clock.CumulVar(manager.NodeToIndex(first_job_node + k))
        )
    for v in range(n_vehicles):
        routing.AddVariableMinimizedByFinalizer(clock.CumulVar(routing.End(v)))

    params = pywrapcp.DefaultRoutingSearchParameters()
    # Insertion, not PATH_CHEAPEST_ARC: a path-building start strands itself in
    # front of a booking fixed later in the day and then finds no solution at all.
    params.first_solution_strategy = (
        routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
    )
    params.local_search_metaheuristic = (
        routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    )
    params.time_limit.FromMilliseconds(int(solve_seconds * 1000))
    solution = routing.SolveWithParameters(params)
    if solution is None:
        # Safety net: start from the bookings alone (always feasible, they passed
        # check_fit) and let local search insert what it can.
        routes = [
            [manager.NodeToIndex(first_job_node + k) for k in _pinned_in_order(pinned, v)]
            for v in range(n_vehicles)
        ]
        start = routing.ReadAssignmentFromRoutes(routes, True)
        solution = routing.SolveFromAssignmentWithParameters(start, params) if start else None
    if solution is None:
        return []

    visits: list[Visit] = []
    for v, t in enumerate(vehicles):
        index = routing.Start(v)
        while not routing.IsEnd(index):
            node = manager.IndexToNode(index) - first_job_node
            if node >= len(pinned):  # a new job, not a fixed booking or the home node
                start = origin + timedelta(minutes=solution.Value(clock.CumulVar(index)))
                visits.append(Visit(job_nodes[node], t, start))
            index = solution.Value(routing.NextVar(index))
    return visits


def _pinned_in_order(pinned: list[tuple[Job, int]], vehicle: int) -> list[int]:
    """Positions (within the job nodes) of one vehicle's bookings, by start time."""
    mine = [(job.scheduled_start, k) for k, (job, v) in enumerate(pinned) if v == vehicle]
    return [k for _, k in sorted(mine, key=lambda pair: pair[0] or datetime.min)]
