"""Weekly days off, leave and the daily break: nobody is booked while they are away,
whichever way the work is handed out."""

import random
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from typing import Any

import pytest

from dispatch_engine.domain import (
    OPERATING_TZ,
    BookedDuringLeave,
    DispatchEngine,
    DomainError,
    GeoPoint,
    Job,
    JobStatus,
    Leave,
    NoAvailableTechnician,
    OnBreak,
    OnLeave,
    Priority,
    ScheduleConflict,
    Technician,
    TimeWindow,
    UnderWayDuringLeave,
    booked_by_technician,
    check_fit,
    earliest_start,
    local_day,
    travel_minutes,
)
from dispatch_engine.domain.optimizer import plan_day

MONDAY = date(2026, 12, 7)
SATURDAY, SUNDAY = MONDAY + timedelta(days=5), MONDAY + timedelta(days=6)
FAST = 0.2  # seconds of search per planned day; plenty for these sizes

HERE, THERE = GeoPoint(41.0, 29.0), GeoPoint(41.0575, 29.0)


def at(hour: int, minute: int = 0, day: date = MONDAY) -> datetime:
    return datetime.combine(day, time(hour, minute), OPERATING_TZ)


EARLY = at(6)


def days(first: date, last: date) -> Leave:
    """Whole days, both included."""
    return Leave(at(0, day=first), at(0, day=last + timedelta(days=1)))


def tech(name: str = "Ada", **kw: Any) -> Technician:
    return Technician(name=name, max_jobs=40, skills=frozenset({"hvac"}), **kw)


def lunch(**kw: Any) -> Technician:
    return tech(break_start=time(12), break_end=time(13), **kw)


def job(title: str = "Fix AC", **kw: Any) -> Job:
    return Job(title=title, skill="hvac", **kw)


def book(technician: Technician, start: datetime, **kw: Any) -> Job:
    booked = job(**kw)
    technician.take(booked, start, [])
    return booked


# --- One booking at a time -----------------------------------------------------------


def test_nobody_works_on_their_weekly_day_off() -> None:
    t = tech(days_off=frozenset({7}))
    with pytest.raises(OnLeave, match="Ada is on leave"):
        t.take(job(), at(9, day=SUNDAY), [])
    t.take(job(), at(9, day=SATURDAY), [])


def test_leave_covers_its_days_and_no_others() -> None:
    tuesday, thursday = MONDAY + timedelta(days=1), MONDAY + timedelta(days=3)
    t = tech(leaves=[days(tuesday, thursday)])
    for off in (tuesday, MONDAY + timedelta(days=2), thursday):
        with pytest.raises(OnLeave):
            check_fit(t, job(), at(9, day=off), [])
    for working in (MONDAY, MONDAY + timedelta(days=4)):
        check_fit(t, job(), at(9, day=working), [])


def test_leave_of_a_few_hours_leaves_the_rest_of_the_day() -> None:
    t = tech(leaves=[Leave(at(14), at(16))])
    check_fit(t, job(), at(13), [])  # ends as the leave begins
    check_fit(t, job(), at(16), [])  # and begins as it ends
    for start in (at(13, 30), at(14), at(15, 59)):
        with pytest.raises(OnLeave):
            check_fit(t, job(), start, [])


def test_no_job_runs_into_the_break() -> None:
    t = lunch()
    check_fit(t, job(), at(11), [])
    check_fit(t, job(), at(13), [])
    for start in (at(11, 30), at(12), at(12, 55)):
        with pytest.raises(OnBreak, match="break 12:00–13:00"):
            check_fit(t, job(), start, [])
    with pytest.raises(OnBreak):  # not even one that begins before it and ends after
        check_fit(t, job(duration_min=180), at(11), [])


def test_the_drive_does_not_come_out_of_the_break() -> None:
    assert travel_minutes(HERE, THERE) == 20
    t = tech(break_start=time(12, 30), break_end=time(13, 30))
    before = book(t, at(11, 20), location=HERE)  # until 12:20
    after = job(location=THERE)
    with pytest.raises(ScheduleConflict, match="busy with"):
        check_fit(t, after, at(13, 30), [before])
    check_fit(t, after, at(13, 40), [before])
    # And the other way round: what is booked after the break is driven to as well.
    late = book(t, at(13, 40), location=THERE)
    with pytest.raises(ScheduleConflict, match="busy with"):
        check_fit(t, job(location=HERE), at(11, 25), [late])
    check_fit(t, job(location=HERE), at(11, 20), [late])


# --- The first start that works -------------------------------------------------------


def test_the_earliest_start_passes_over_days_off() -> None:
    saturday_evening = at(18, day=SATURDAY)
    assert local_day(earliest_start(tech(), job(), [], saturday_evening)) == SUNDAY  # type: ignore[arg-type]
    t = tech(days_off=frozenset({7}), leaves=[days(MONDAY, MONDAY)])
    assert earliest_start(t, job(), [], saturday_evening) == at(8, day=MONDAY + timedelta(days=7))
    assert earliest_start(t, job(), [], EARLY) == at(8, day=MONDAY + timedelta(days=1))


def test_the_earliest_start_waits_out_the_break() -> None:
    t = lunch()
    long = job(duration_min=90)
    assert earliest_start(t, long, [], at(10, 30)) == at(10, 30)  # ends as it begins
    assert earliest_start(t, long, [], at(10, 35)) == at(13)
    t = tech(break_start=time(12, 30), break_end=time(13, 30))
    before = book(t, at(11, 20), location=HERE)
    assert earliest_start(t, job(location=THERE), [before], at(12)) == at(13, 40)


def test_no_start_when_the_whole_search_is_leave() -> None:
    t = tech(leaves=[days(MONDAY, MONDAY + timedelta(days=30))])
    assert earliest_start(t, job(), [], EARLY) is None
    window = TimeWindow(at(12), at(12, 30))  # the customer's hours are all break
    assert earliest_start(lunch(), job(window=window), [], EARLY) is None


# --- Random weeks, checked by counting minutes ------------------------------------------


def _minutes(start: datetime, end: datetime) -> Iterator[datetime]:
    while start < end:
        yield start
        start += timedelta(minutes=1)


def _away(t: Technician, moment: datetime) -> bool:
    local = moment.astimezone(OPERATING_TZ)
    return (
        local.isoweekday() in t.days_off
        or any(leave.start <= moment < leave.end for leave in t.leaves)
        or (
            t.break_start is not None
            and t.break_end is not None
            and t.break_start <= local.time() < t.break_end
        )
    )


def assert_hours_are_kept(technicians: list[Technician], jobs: list[Job]) -> None:
    """Without the rules under test: no minute of work while away or off shift, and
    between two jobs of a day enough working minutes to drive."""
    booked = booked_by_technician(jobs)
    for t in technicians:
        mine = sorted((j.scheduled_start, j.scheduled_end, j) for j in booked.get(t.id, []))
        for start, end, _ in mine:
            assert start is not None and end is not None
            assert not any(_away(t, m) for m in _minutes(start, end))
            assert t.shift_start <= start.astimezone(OPERATING_TZ).time()
            assert end.astimezone(OPERATING_TZ).time() <= t.shift_end
        for (_, left_at, a), (arrives, _, b) in pairwise(mine):
            assert left_at is not None and arrives is not None and left_at <= arrives
            if local_day(left_at) == local_day(arrives):
                to_drive = sum(not _away(t, m) for m in _minutes(left_at, arrives))
                assert to_drive >= travel_minutes(a.location, b.location)


def _week(seed: int) -> tuple[list[Technician], list[Job], random.Random]:
    rng = random.Random(seed)

    def point() -> GeoPoint:
        return GeoPoint(41.0 + rng.uniform(-0.08, 0.08), 29.0 + rng.uniform(-0.12, 0.12))

    def leave() -> Leave:
        day = MONDAY + timedelta(days=rng.randint(0, 5))
        if rng.random() < 0.5:
            return days(day, day + timedelta(days=rng.randint(0, 2)))
        begins = at(rng.randint(8, 14), rng.choice((0, 30)), day)
        return Leave(begins, begins + timedelta(minutes=rng.choice((60, 90, 180, 300))))

    breaks = [(None, None), (time(12), time(13)), (time(12, 30), time(13)), (time(13), time(14))]
    technicians = []
    for i in range(rng.randint(2, 4)):
        pause = rng.choice(breaks)
        technicians.append(
            tech(
                f"T{i}",
                home=point(),
                shift_start=time(rng.choice((8, 9))),
                shift_end=time(rng.choice((16, 17, 18))),
                break_start=pause[0],
                break_end=pause[1],
                days_off=frozenset(rng.sample(range(1, 8), rng.randint(0, 2))),
                leaves=[leave() for _ in range(rng.randint(0, 2))],
            )
        )
    jobs = []
    for i in range(rng.randint(15, 30)):
        opens = at(rng.randint(8, 15), day=MONDAY + timedelta(days=rng.randint(0, 3)))
        window = TimeWindow(opens, opens + timedelta(hours=2)) if rng.random() < 0.6 else None
        jobs.append(
            job(
                f"J{i}",
                location=point(),
                duration_min=rng.choice((30, 45, 60, 90, 120)),
                window=window,
                priority=rng.choice(list(Priority)),
            )
        )
    return technicians, jobs, rng


@pytest.mark.parametrize("seed", range(12))
def test_bookings_one_by_one_and_by_hand_keep_everyones_hours(seed: int) -> None:
    technicians, jobs, rng = _week(seed)
    half = len(jobs) // 2

    for j in jobs[:half]:  # quick dispatch
        try:
            DispatchEngine().dispatch(j, technicians, booked_by_technician(jobs), EARLY)
        except NoAvailableTechnician:
            continue
    for j in jobs[half:]:  # dropped on the board, wherever the office tries
        for _ in range(25):
            t = rng.choice(technicians)
            start = at(8, day=MONDAY + timedelta(days=rng.randint(0, 6)))
            start += timedelta(minutes=15 * rng.randint(0, 40))
            try:
                t.take(j, start, booked_by_technician(jobs).get(t.id, []), EARLY)
            except DomainError:
                continue
            break

    assert sum(j.status is JobStatus.ASSIGNED for j in jobs) >= half
    assert_hours_are_kept(technicians, jobs)


@pytest.mark.parametrize("seed", range(6))
def test_a_batch_keeps_everyones_hours_around_what_is_booked(seed: int) -> None:
    technicians, jobs, _ = _week(seed)
    for j in jobs[:5]:
        try:
            DispatchEngine().dispatch(j, technicians, booked_by_technician(jobs), EARLY)
        except NoAvailableTechnician:
            continue

    plan = DispatchEngine().dispatch_all(
        jobs, technicians, booked_by_technician(jobs), EARLY, solve_seconds=FAST
    )

    assert plan.assignments
    assert_hours_are_kept(technicians, jobs)


@pytest.mark.parametrize("seed", range(6))
def test_the_solver_and_the_booking_rules_agree(seed: int) -> None:
    """A start the solver likes and check_fit refuses would be dropped without a word,
    and a job with it."""
    technicians, jobs, _ = _week(seed)
    agreed = 0
    for offset in range(4):
        day = MONDAY + timedelta(days=offset)
        for t in technicians:
            booked: list[Job] = []
            for visit in sorted(
                plan_day(day, jobs, [t], {}, EARLY, solve_seconds=FAST / 2), key=lambda v: v.start
            ):
                check_fit(t, visit.job, visit.start, booked, EARLY)
                booked.append(replace(visit.job, scheduled_start=visit.start))
                agreed += 1
    assert agreed


@pytest.mark.parametrize("seed", range(20))
def test_the_earliest_start_is_the_first_of_all_starts_that_fit(seed: int) -> None:
    technicians, jobs, rng = _week(1000 + seed)
    for j in jobs[:12]:
        try:
            DispatchEngine().dispatch(j, technicians, booked_by_technician(jobs), EARLY)
        except NoAvailableTechnician:
            continue
    now = EARLY + timedelta(minutes=5 * rng.randint(0, 400))
    for t in technicians:
        booked = booked_by_technician(jobs).get(t.id, [])
        for j in jobs[12:15]:
            first = None
            for slot in range(7 * 24 * 12):
                start = now + timedelta(minutes=5 * slot)
                if local_day(start) > local_day(now) + timedelta(days=6):
                    break
                try:
                    check_fit(t, j, start, booked)
                except ScheduleConflict:
                    continue
                first = start
                break
            assert earliest_start(t, j, booked, now) == first


# --- The batch ------------------------------------------------------------------------


def test_work_goes_to_whoever_is_not_on_leave() -> None:
    near = tech("Near", home=HERE, leaves=[days(MONDAY, MONDAY)])
    far = tech("Far", home=THERE)
    all_monday = TimeWindow(at(8), at(17))
    today = [job(f"J{i}", location=HERE, window=all_monday) for i in range(3)]

    DispatchEngine().dispatch_all(today, [near, far], {}, EARLY, solve_seconds=FAST)

    assert {j.technician_id for j in today} == {far.id}


def test_a_batch_works_around_the_break_and_what_is_booked_next_to_it() -> None:
    t = lunch()
    booked = [book(t, at(11), location=HERE)]
    booked.append(job(location=THERE))
    t.take(booked[1], at(13, 20), booked[:1])  # the drive between them fills what is left
    waiting = [job(f"J{i}", location=HERE, window=TimeWindow(at(8), at(17))) for i in range(4)]

    plan = DispatchEngine().dispatch_all(waiting, [t], {t.id: booked}, EARLY, solve_seconds=FAST)

    assert len(plan.assignments) == 4
    assert_hours_are_kept([t], [*waiting, *booked])


def test_a_break_and_leave_that_overlap_are_one_stretch() -> None:
    t = lunch(leaves=[Leave(at(12, 30), at(15))])
    before = book(t, at(10, 50), location=HERE)  # until 11:50, so 10 minutes to drive
    assert earliest_start(t, job(location=THERE), [before], at(11, 50)) == at(15, 10)

    t = lunch(leaves=[Leave(at(12, 30), at(15))])
    waiting = [job(f"J{i}", window=TimeWindow(at(8), at(17))) for i in range(4)]
    plan = DispatchEngine().dispatch_all(waiting, [t], {}, EARLY, solve_seconds=FAST)
    assert len(plan.assignments) == 4
    assert_hours_are_kept([t], waiting)


def test_a_plan_started_from_the_bookings_alone_knows_the_break(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ortools.constraint_solver import pywrapcp

    monkeypatch.setattr(pywrapcp.RoutingModel, "SolveWithParameters", lambda self, params: None)
    t = lunch()
    booked = book(t, at(13))
    waiting = job(window=TimeWindow(at(11, 30), at(16)))
    [visit] = plan_day(MONDAY, [waiting], [t], {t.id: [booked]}, EARLY, solve_seconds=FAST)
    assert visit.start == at(14)


# --- Changing somebody's hours -----------------------------------------------------------


def test_a_break_or_day_off_over_booked_work_is_refused() -> None:
    t = tech()
    noon = book(t, at(12), title="Noon job")
    with pytest.raises(OnBreak, match="'Noon job' is booked 12:00–13:00") as refused:
        t.revise(lunch(), [noon])
    assert refused.value.jobs == [noon]
    with pytest.raises(OnLeave):
        t.revise(tech(days_off=frozenset({1})), [noon])
    assert (t.break_start, t.days_off) == (None, frozenset())

    t.revise(tech(break_start=time(13), break_end=time(14), days_off=frozenset({7})), [noon])
    assert (t.break_start, t.break_end, t.days_off) == (time(13), time(14), frozenset({7}))


def test_a_break_that_leaves_no_time_to_drive_is_refused_too() -> None:
    t = tech()
    before = book(t, at(11), location=HERE)
    after = job("After lunch", location=THERE)
    t.take(after, at(13), [before])
    with pytest.raises(ScheduleConflict) as refused:
        t.revise(lunch(), [after, before])
    assert refused.value.jobs == [after]  # the first of the two can stay


def test_a_new_break_is_weighed_together_with_leave() -> None:
    t = tech(leaves=[Leave(at(13), at(14))])
    before = book(t, at(11), location=HERE)
    after = job(location=THERE)
    t.take(after, at(14, 10), [before])
    with pytest.raises(ScheduleConflict):  # two hours off and the drive do not fit between
        t.revise(lunch(), [before, after])


def test_editing_somebody_keeps_their_leave() -> None:
    leave = days(MONDAY, MONDAY)
    t = tech(leaves=[leave])
    t.revise(tech("Ada L."), [])
    assert (t.name, t.leaves) == ("Ada L.", [leave])


def test_impossible_hours_are_refused() -> None:
    for start, end in ((time(12), None), (time(13), time(12)), (time(7), time(9))):
        with pytest.raises(ValueError):
            tech(break_start=start, break_end=end)
    with pytest.raises(ValueError):
        tech(days_off=frozenset({0}))
    with pytest.raises(ValueError):
        Leave(at(12), at(12))
    with pytest.raises(ValueError):
        Leave(datetime(2026, 12, 7), datetime(2026, 12, 8))  # naive


# --- Going on leave with work on the books ------------------------------------------------


def test_leave_over_booked_work_names_it_and_changes_nothing() -> None:
    t = tech()
    monday = book(t, at(9), title="Monday")
    tuesday = book(t, at(9, day=MONDAY + timedelta(days=1)), title="Tuesday")
    with pytest.raises(BookedDuringLeave) as refused:
        t.go_on_leave(days(MONDAY, MONDAY), [tuesday, monday])
    assert refused.value.jobs == [monday]
    assert (t.leaves, monday.status, t.load) == ([], JobStatus.ASSIGNED, 2)


def test_leave_can_send_booked_work_back_to_the_queue() -> None:
    t = tech()
    monday = book(t, at(9), title="Monday")
    tuesday = book(t, at(9, day=MONDAY + timedelta(days=1)), title="Tuesday")
    leave = days(MONDAY, MONDAY)

    assert t.go_on_leave(leave, [tuesday, monday], release=True) == [monday]

    assert (monday.status, monday.technician_id) == (JobStatus.PENDING, None)
    assert (tuesday.status, t.job_ids, t.leaves) == (JobStatus.ASSIGNED, [tuesday.id], [leave])


def test_work_under_way_does_not_go_back() -> None:
    t = tech()
    started = book(t, at(9))
    started.transition_to(JobStatus.EN_ROUTE)
    with pytest.raises(UnderWayDuringLeave) as refused:
        t.go_on_leave(days(MONDAY, MONDAY), [started], release=True)
    assert refused.value.jobs == [started]
    # From the end of that job on, there is nothing in the way.
    assert t.go_on_leave(Leave(at(10), at(17)), [started], release=True) == []


def test_a_job_that_can_no_longer_be_reached_goes_back_too() -> None:
    t = tech()
    before = book(t, at(10), location=HERE)
    after = job(location=THERE)
    t.take(after, at(13), [before])
    assert t.go_on_leave(Leave(at(11), at(13)), [before, after], release=True) == [after]


def test_leave_is_kept_in_order() -> None:
    t = tech()
    later, sooner = days(SUNDAY, SUNDAY), days(MONDAY, MONDAY)
    t.go_on_leave(later, [])
    t.go_on_leave(sooner, [])
    assert t.leaves == [sooner, later]
