"""Who-gets-which-job as a min-cost max-flow problem (OR-Tools).

Greedy dispatch is order-dependent: the first job in line can take the only
technician a later job could have used. solve_assignments therefore looks at the
whole batch at once and solves it as a flow network:

    job --(cap 1, cost 0)--> eligible technician --(cap 1, cost load+k)--> sink

Every job supplies one unit. Every technician has one unit-capacity arc to the
sink per free slot, priced at current load + k for k = 1..free, so each extra
job on the same technician costs one more than the last.
solve_max_flow_with_min_cost delivers both objectives in one polynomial-time
solve: the maximum flow is the largest number of jobs that can be matched at all,
and among those the cheapest is the one whose resulting loads are most even.

This decides *who*, not *when*: the engine then gives each matched job its
earliest feasible start on that technician's day (see engine.dispatch_all).
"""

from collections.abc import Callable
from uuid import UUID

from ortools.graph.python import min_cost_flow

from .models import Job, Technician

Eligible = Callable[[Job, Technician], bool]


def solve_assignments(
    jobs: list[Job], technicians: list[Technician], eligible: Eligible
) -> dict[UUID, Technician]:
    """The largest, most evenly spread matching of jobs to eligible technicians."""
    candidates = [(job, t) for job in jobs for t in technicians if eligible(job, t)]
    if not candidates:
        return {}  # empty batch, nobody free, or nobody eligible — nothing to solve

    job_node = {job.id: n for n, job in enumerate(jobs)}
    tech_node = {t.id: n for n, t in enumerate(technicians, start=len(jobs))}
    sink = len(jobs) + len(technicians)

    smcf = min_cost_flow.SimpleMinCostFlow()
    for node in job_node.values():
        smcf.set_node_supply(node, 1)
    arcs = [
        (smcf.add_arc_with_capacity_and_unit_cost(job_node[job.id], tech_node[t.id], 1, 0), job, t)
        for job, t in candidates
    ]
    for t in technicians:
        for slot in range(1, t.max_jobs - t.load + 1):
            smcf.add_arc_with_capacity_and_unit_cost(tech_node[t.id], sink, 1, t.load + slot)
    smcf.set_node_supply(sink, -len(jobs))

    # The shipped stub leaves this one method unannotated; everything else is typed.
    status = smcf.solve_max_flow_with_min_cost()  # type: ignore[no-untyped-call]
    if status != smcf.OPTIMAL:
        raise RuntimeError(f"min-cost-flow solver did not reach OPTIMAL: {status}")

    return {job.id: t for arc, job, t in arcs if smcf.flow(arc)}
