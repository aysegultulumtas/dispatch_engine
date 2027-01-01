from datetime import UTC, date, datetime, timedelta

import pytest

from dispatch_engine.demo.seed import (
    JOB_COUNT,
    build_demo,
    default_day,
    demo_customers,
    demo_devices,
    demo_history,
    demo_service_types,
    demo_unfinished,
)
from dispatch_engine.domain import OPERATING_TZ, DispatchEngine, JobStatus, booked_by_technician

DAY = date(2026, 12, 7)


def test_demo_is_deterministic() -> None:
    first, second = build_demo(DAY), build_demo(DAY)
    assert [(j.title, j.location, j.window) for j in first[1]] == [
        (j.title, j.location, j.window) for j in second[1]
    ]
    assert len(first[1]) == JOB_COUNT


def test_demo_day_is_mostly_plannable_and_every_plan_is_valid() -> None:
    technicians, jobs = build_demo(DAY)
    six_am = datetime(2026, 12, 7, 6, tzinfo=OPERATING_TZ)
    plan = DispatchEngine().dispatch_all(jobs, technicians, {}, not_before=six_am, solve_seconds=1)
    assert len(plan.assignments) >= JOB_COUNT * 0.6  # a busy but workable day, not a trivial one
    # The point of the solver: at least as many jobs as one-at-a-time greedy, with less driving.
    assert len(plan.assignments) >= plan.report.baseline_placed
    assert plan.report.drive_minutes < plan.report.baseline_drive_minutes
    assert len(plan.report.unplaced) == JOB_COUNT - len(plan.assignments)
    for mine in booked_by_technician(jobs).values():
        mine.sort(key=lambda j: j.scheduled_start)  # type: ignore[arg-type,return-value]
        for a, b in zip(mine, mine[1:], strict=False):
            assert a.scheduled_end <= b.scheduled_start  # type: ignore[operator]
        assert all(j.window.contains(j.scheduled_start) for j in mine)  # type: ignore[union-attr,arg-type]


def test_default_day_switches_to_tomorrow_in_the_afternoon() -> None:
    assert default_day(datetime(2026, 12, 7, 6, tzinfo=UTC)) == DAY  # 09:00 local
    assert default_day(datetime(2026, 12, 7, 12, tzinfo=UTC)) == date(2026, 12, 8)  # 15:00 local


def test_plans_around_the_mornings_existing_bookings() -> None:
    # Regression: with the day's first jobs already booked (as the demo reset does)
    # and planning started the afternoon before, a path-building first solution
    # found nothing at all and every job was reported as unplaced.
    technicians, jobs = build_demo(DAY)
    six_am = datetime(2026, 12, 7, 6, tzinfo=OPERATING_TZ)
    engine, booked = DispatchEngine(), {t.id: [] for t in technicians}  # type: ignore[var-annotated]
    for job in jobs[:8]:
        chosen = engine.dispatch(job, technicians, booked, six_am)
        booked[chosen.id].append(job)
    afternoon_before = datetime(2026, 12, 6, 15, 44, tzinfo=OPERATING_TZ)

    plan = engine.dispatch_all(jobs, technicians, booked, afternoon_before, solve_seconds=1)

    assert len(plan.assignments) >= plan.report.baseline_placed > 0


@pytest.mark.parametrize("seed", [2026, 1, 2, 3, 4])  # the demo day and four others
def test_the_published_gain_over_the_nearest_technician_holds(seed: int) -> None:
    # The README's claim, kept honest: more jobs and less driving per job than
    # sending the nearest technician, not only on the one day that is shown.
    technicians, jobs = build_demo(DAY, seed)
    six_am = datetime(2026, 12, 7, 6, tzinfo=OPERATING_TZ)
    plan = DispatchEngine().dispatch_all(jobs, technicians, {}, not_before=six_am, solve_seconds=1)
    report, booked = plan.report, len(plan.assignments)
    assert booked >= report.baseline_placed
    assert report.drive_minutes / booked < report.baseline_drive_minutes / report.baseline_placed


def test_every_demo_job_belongs_to_one_customer_with_their_phone() -> None:
    _, jobs = build_demo(DAY)
    customers = {c.id: c for c in demo_customers(jobs)}
    assert len({c.name for c in customers.values()}) == len(customers)
    for job in jobs:
        assert job.customer_id is not None
        customer = customers[job.customer_id]
        assert (job.customer_name, job.customer_phone) == (customer.name, customer.phone)


def test_the_demo_has_maintenance_both_overdue_and_coming_up() -> None:
    _, jobs = build_demo(DAY)
    customers = demo_customers(jobs)
    devices = demo_devices(DAY, customers, jobs)

    due = sorted(d.next_due_on for d in devices if d.next_due_on)
    assert due[0] < DAY < due[-1] - timedelta(days=30)  # late, soon and further out
    linked = [j for j in jobs if j.maintenance]
    assert linked and all(j.device_label and j.customer_id for j in linked)
    owners = {d.id: d.customer_id for d in devices}
    assert all(owners[j.device_id] == j.customer_id for j in linked)  # type: ignore[index]


def test_the_demo_has_past_visits_with_money_in_and_out() -> None:
    technicians, jobs = build_demo(DAY)
    customers = {c.id for c in demo_customers(jobs)}

    history = demo_history(DAY, technicians, jobs)

    crew = {t.id: t for t in technicians}
    for visit, payment in history:
        assert visit.status is JobStatus.COMPLETED and visit.customer_id in customers
        assert visit.completed_at is not None and visit.completed_at.date() < DAY
        assert visit.technician_id is not None
        assert visit.skill in crew[visit.technician_id].skills
        assert visit.paid_kurus == (payment.amount_kurus if payment else 0)
    owed = [visit.balance_kurus for visit, _ in history]
    assert 0 in owed and any(owed)  # some settled, some still to collect


def test_every_demo_service_type_is_work_the_crew_does() -> None:
    technicians, jobs = build_demo(DAY)
    crew = {skill for t in technicians for skill in t.skills}
    offered = demo_service_types()
    assert {s.skill for s in offered} == crew == {j.skill for j in jobs}
    assert len({s.name for s in offered}) == len(offered)
    assert any(s.fee_kurus is None for s in offered)  # one that is priced on site


def test_the_demo_has_a_visit_waiting_for_a_part() -> None:
    technicians, jobs = build_demo(DAY)
    customers = {c.id for c in demo_customers(jobs)}

    visit, follow_up = demo_unfinished(DAY, technicians, jobs)

    assert visit.status is JobStatus.COMPLETED and visit.outcome is not None
    assert visit.completed_at is not None and visit.completed_at.date() < DAY
    crew = {t.id: t for t in technicians}
    assert visit.technician_id is not None and visit.skill in crew[visit.technician_id].skills
    assert follow_up.follows_job_id == visit.id and follow_up.awaiting_parts
    assert follow_up.customer_id in customers and follow_up.notes
    assert follow_up not in jobs  # the day's forty stay as they are published
