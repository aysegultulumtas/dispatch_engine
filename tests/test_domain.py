import copy
import random
from datetime import UTC, date, datetime, time, timedelta

import pytest

from dispatch_engine.domain import (
    OPERATING_TZ,
    Assignment,
    Booked,
    CapacityExceeded,
    DispatchEngine,
    DispatchRun,
    DispatchRunStatus,
    GeoPoint,
    InvalidTransition,
    Job,
    JobStatus,
    NoAvailableTechnician,
    Priority,
    ScheduleConflict,
    SkillMismatch,
    Technician,
    TechnicianUnavailable,
    TimeWindow,
    booked_by_technician,
)

DAY = date(2026, 12, 7)


def at(hour: int, minute: int = 0, day: date = DAY) -> datetime:
    return datetime.combine(day, time(hour, minute), OPERATING_TZ)


EARLY = at(6)  # "now" for most tests: before anyone's shift starts
FAST = 0.2  # seconds of guided local search per planned day; plenty for these sizes


def _plan(
    jobs: list[Job], technicians: list[Technician], booked: Booked, not_before: datetime
) -> list[Assignment]:
    return (
        DispatchEngine()
        .dispatch_all(jobs, technicians, booked, not_before, solve_seconds=FAST)
        .assignments
    )


def tech(name: str = "Ada", max_jobs: int = 2, *skills: str, **kw: object) -> Technician:
    return Technician(name=name, max_jobs=max_jobs, skills=frozenset(skills or ("hvac",)), **kw)  # type: ignore[arg-type]


def job(title: str = "Fix AC", skill: str = "hvac", **kw: object) -> Job:
    return Job(title=title, skill=skill, **kw)  # type: ignore[arg-type]


# --- Technician.take: skill, capacity, activity --------------------------------


def test_technician_takes_job_at_a_time() -> None:
    t, j = tech(), job()
    t.take(j, at(9), [])
    assert (j.status, j.technician_id, j.scheduled_start) == (JobStatus.ASSIGNED, t.id, at(9))
    assert j.scheduled_end == at(10)
    assert t.load == 1


def test_technician_refuses_over_capacity() -> None:
    t = tech(max_jobs=1)
    first = job("A")
    t.take(first, at(9), [])
    with pytest.raises(CapacityExceeded):
        t.take(job("B"), at(13), [first])
    assert t.load == 1


def test_technician_refuses_unknown_skill() -> None:
    with pytest.raises(SkillMismatch):
        tech().take(job(skill="electrical"), at(9), [])


def test_inactive_technician_takes_nothing() -> None:
    t = tech(active=False)
    assert not t.can_take(job())
    with pytest.raises(TechnicianUnavailable):
        t.take(job(), at(9), [])


def test_moving_a_held_job_does_not_need_a_free_slot() -> None:
    t, j = tech(max_jobs=1), job()
    t.take(j, at(9), [])
    t.take(j, at(11), [j])  # reschedule on the same technician: still one slot
    assert (j.scheduled_start, t.load) == (at(11), 1)


# --- Time rules: shift, window, overlap with drive time --------------------------


def test_job_must_fit_inside_the_shift() -> None:
    t = tech(shift_start=time(9), shift_end=time(17))
    with pytest.raises(ScheduleConflict, match="shift is 09:00–17:00"):
        t.take(job(), at(8, 30), [])
    with pytest.raises(ScheduleConflict):
        t.take(job(duration_min=90), at(16), [])  # would end 17:30
    t.take(job(duration_min=60), at(16), [])  # ends exactly at 17:00


def test_start_must_fall_inside_the_arrival_window() -> None:
    j = job(window=TimeWindow(at(10), at(12)))
    with pytest.raises(ScheduleConflict, match="must start between 10:00 and 12:00"):
        tech().take(j, at(12, 5), [])
    tech().take(j, at(12), [])  # arriving at the end of the window is on time


def test_cannot_book_in_the_past() -> None:
    with pytest.raises(ScheduleConflict, match="in the past"):
        tech().take(job(), at(9), [], not_before=at(10))


def test_overlap_counts_drive_time_between_jobs() -> None:
    kadikoy, besiktas = GeoPoint(40.9905, 29.0290), GeoPoint(41.0430, 29.0070)
    t = tech(max_jobs=3)
    first = job("Kadıköy", location=kadikoy)
    t.take(first, at(9), [])  # 09:00–10:00
    second = job("Beşiktaş", location=besiktas)
    with pytest.raises(ScheduleConflict, match="busy with 'Kadıköy' 09:00–10:00"):
        t.take(second, at(10), [first])  # no time to cross the city
    t.take(second, at(10, 30), [first])


def test_earliest_start_skips_past_booked_jobs_and_drive_time() -> None:
    from dispatch_engine.domain import earliest_start

    t = tech(max_jobs=3)
    here = GeoPoint(41.0, 29.0)
    booked = job("Booked", location=here, duration_min=120)
    t.take(booked, at(8), [])
    candidate = job("Next door", location=GeoPoint(41.0, 29.0))
    assert earliest_start(t, candidate, [booked], EARLY) == at(10).astimezone(UTC)


def test_earliest_start_without_window_rolls_to_the_next_day() -> None:
    from dispatch_engine.domain import earliest_start

    late = at(18)
    assert earliest_start(tech(), job(), [], late) == at(8, day=DAY + timedelta(days=1))


def test_earliest_start_respects_the_window_and_gives_up_after_it() -> None:
    from dispatch_engine.domain import earliest_start

    j = job(window=TimeWindow(at(13), at(15)))
    assert earliest_start(tech(), j, [], EARLY) == at(13)
    assert earliest_start(tech(), j, [], at(15, 1)) is None


# --- Job lifecycle ----------------------------------------------------------------


def test_full_field_lifecycle() -> None:
    t, j = tech(), job()
    t.take(j, at(9), [])
    for status in (JobStatus.EN_ROUTE, JobStatus.ON_SITE, JobStatus.COMPLETED):
        j.transition_to(status)
    assert j.status is JobStatus.COMPLETED
    t.release(j)
    assert t.load == 0


@pytest.mark.parametrize(
    ("path", "illegal"),
    [
        ([], JobStatus.COMPLETED),  # pending: never assigned
        ([], JobStatus.EN_ROUTE),
        ([JobStatus.EN_ROUTE], JobStatus.ASSIGNED),
        ([JobStatus.COMPLETED], JobStatus.CANCELLED),  # terminal
        ([JobStatus.CANCELLED], JobStatus.EN_ROUTE),  # terminal
    ],
)
def test_illegal_transitions_are_rejected(path: list[JobStatus], illegal: JobStatus) -> None:
    j = job()
    if path:
        tech().take(j, at(9), [])
        for status in path:
            j.transition_to(status)
    with pytest.raises(InvalidTransition):
        j.transition_to(illegal)


def test_unassign_returns_job_to_the_queue_until_the_technician_sets_off() -> None:
    j = job()
    tech().take(j, at(9), [])
    j.unassign()
    assert (j.status, j.technician_id, j.scheduled_start) == (JobStatus.PENDING, None, None)
    tech().take(j, at(9), [])
    j.transition_to(JobStatus.EN_ROUTE)
    with pytest.raises(InvalidTransition):
        j.unassign()
    with pytest.raises(InvalidTransition):
        tech("Bob").take(j, at(11), [])  # cannot be moved once on the road


def test_pending_job_can_be_cancelled() -> None:
    j = job()
    j.transition_to(JobStatus.CANCELLED)
    assert not j.is_open


def test_invalid_values_are_refused() -> None:
    with pytest.raises(ValueError):
        TimeWindow(at(12), at(10))
    with pytest.raises(ValueError):
        TimeWindow(datetime(2026, 12, 7, 10), datetime(2026, 12, 7, 12))  # naive
    with pytest.raises(ValueError):
        job(duration_min=0)
    with pytest.raises(ValueError):
        tech(shift_start=time(18), shift_end=time(9))
    with pytest.raises(ValueError):
        GeoPoint(91, 0)


# --- Greedy single-job dispatch -------------------------------------------------


def test_dispatch_picks_whoever_can_start_first() -> None:
    busy, free, wrong = tech("Busy"), tech("Free"), tech("Wrong", 2, "plumbing")
    blocker = job("Blocker")
    busy.take(blocker, at(8), [])
    j = job("Y")
    chosen = DispatchEngine().dispatch(j, [busy, free, wrong], {busy.id: [blocker]}, EARLY)
    assert chosen is free
    assert j.scheduled_start == at(8)


def test_dispatch_prefers_least_loaded_when_start_times_tie() -> None:
    loaded, idle = tech("Loaded", 3), tech("Idle", 3)
    afternoon = job("Afternoon")
    loaded.take(afternoon, at(15), [])
    chosen = DispatchEngine().dispatch(job("Y"), [loaded, idle], {loaded.id: [afternoon]}, EARLY)
    assert chosen is idle


def test_dispatch_raises_when_nobody_can_take_it() -> None:
    t = tech(max_jobs=1)
    held = job("X")
    t.take(held, at(9), [])
    with pytest.raises(NoAvailableTechnician):
        DispatchEngine().dispatch(job("Y"), [t], {t.id: [held]}, EARLY)


def test_dispatch_refuses_a_job_that_is_not_pending() -> None:
    t, j = tech(), job()
    t.take(j, at(9), [])
    with pytest.raises(InvalidTransition):
        DispatchEngine().dispatch(j, [t], {t.id: [j]}, EARLY)


# --- Batch dispatch ---------------------------------------------------------------


def test_dispatch_all_assigns_what_it_can_and_skips_the_rest() -> None:
    t = tech(max_jobs=1)
    hvac_job, plumbing_job = job("X"), job("Y", "plumbing")
    assignments = _plan([hvac_job, plumbing_job], [t], {}, EARLY)
    assert assignments == [Assignment(hvac_job.id, t.id, at(8))]
    assert plumbing_job.status is JobStatus.PENDING


def test_dispatch_all_on_empty_input_returns_empty() -> None:
    assert _plan([], [tech()], {}, EARLY) == []
    assert _plan([job()], [], {}, EARLY) == []


def test_dispatch_all_is_not_fooled_by_job_order() -> None:
    # Ada is the only one who can do electrical; Bob can only do hvac. Greedy
    # (whoever starts first, least loaded on a tie) hands the hvac job to Ada,
    # and the electrical job then has nobody. The global optimum sends hvac to Bob.
    ada, bob = tech("Ada", 1, "hvac", "electrical"), tech("Bob", 1, "hvac")
    hvac_job, electrical_job = job("AC"), job("Wiring", "electrical")

    probe = job("probe")
    assert DispatchEngine().dispatch(probe, [ada, bob], {}, EARLY) is ada  # the trap
    ada.release(probe)

    assignments = _plan([hvac_job, electrical_job], [ada, bob], {}, EARLY)
    assert {(a.job_id, a.technician_id) for a in assignments} == {
        (hvac_job.id, bob.id),
        (electrical_job.id, ada.id),
    }


def test_dispatch_all_places_urgent_work_first_when_time_is_short() -> None:
    t = tech(max_jobs=5, shift_start=time(8), shift_end=time(10))
    this_morning = TimeWindow(at(8), at(9))
    low = job("Low", priority=Priority.LOW, duration_min=120, window=this_morning)
    urgent = job("Urgent", priority=Priority.URGENT, duration_min=120, window=this_morning)
    assignments = _plan([low, urgent], [t], {}, EARLY)
    assert [a.job_id for a in assignments] == [urgent.id]


def test_the_run_is_compared_with_sending_the_nearest_technician() -> None:
    # The nearby technician starts at noon, the far one at eight. A dispatcher by
    # hand picks the near one; picking whoever starts first would flatter the solver.
    near = tech("Near", 1, home=GeoPoint(41.00, 29.00), shift_start=time(12), shift_end=time(18))
    far = tech("Far", 1, home=GeoPoint(41.10, 29.00), shift_start=time(8), shift_end=time(18))
    next_door = job(location=GeoPoint(41.00, 29.001))
    report = (
        DispatchEngine()
        .dispatch_all([next_door], [near, far], {}, EARLY, solve_seconds=FAST)
        .report
    )
    assert report.baseline_placed == 1
    assert report.baseline_drive_km < 1  # not the 14 km from the early starter
    assert report.baseline_drive_km == report.drive_km


def test_dispatch_all_sequences_a_day_around_windows_and_booked_work() -> None:
    t = tech(max_jobs=5)
    booked = job("Already booked")
    t.take(booked, at(8), [])  # 08:00–09:00
    windowed = job("Afternoon only", window=TimeWindow(at(14), at(16)))
    anytime = job("Anytime")
    _plan([windowed, anytime], [t], {t.id: [booked]}, EARLY)
    assert anytime.scheduled_start == at(9)
    assert windowed.scheduled_start == at(14)


def _assert_schedule_is_valid(jobs: list[Job], technicians: list[Technician]) -> None:
    by_tech = booked_by_technician(jobs)
    for t in technicians:
        mine = sorted(by_tech.get(t.id, []), key=lambda j: j.scheduled_start or EARLY)
        assert len(mine) <= t.max_jobs
        for j in mine:
            assert j.skill in t.skills
            assert j.window is None or j.window.contains(j.scheduled_start)  # type: ignore[arg-type]
        for a, b in zip(mine, mine[1:], strict=False):
            assert a.scheduled_end <= b.scheduled_start  # type: ignore[operator]


@pytest.mark.parametrize("seed", range(8))
def test_dispatch_all_respects_every_rule_and_never_trails_greedy(seed: int) -> None:
    rng = random.Random(seed)
    skills = ("hvac", "plumbing", "electrical", "network")
    technicians = [
        tech(f"T{i}", rng.randint(1, 4), *rng.sample(skills, rng.randint(1, 3)))
        for i in range(rng.randint(1, 6))
    ]
    jobs = [job(f"J{i}", rng.choice(skills)) for i in range(rng.randint(1, 20))]
    greedy_jobs, greedy_technicians = copy.deepcopy((jobs, technicians))

    assignments = _plan(jobs, technicians, {}, EARLY)

    assigned = {a.job_id for a in assignments}
    assert len(assigned) == len(assignments)
    assert all(j.status is JobStatus.PENDING for j in jobs if j.id not in assigned)
    _assert_schedule_is_valid(jobs, technicians)

    greedy, schedule = 0, {t.id: [] for t in greedy_technicians}  # type: ignore[var-annotated]
    for j in greedy_jobs:
        try:
            chosen = DispatchEngine().dispatch(j, greedy_technicians, schedule, EARLY)
        except NoAvailableTechnician:
            continue
        schedule[chosen.id].append(j)
        greedy += 1
    assert len(assignments) >= greedy


@pytest.mark.parametrize("seed", range(6))
def test_dispatch_all_with_windows_locations_and_shifts_stays_valid(seed: int) -> None:
    rng = random.Random(100 + seed)
    skills = ("hvac", "plumbing", "electrical")

    def point() -> GeoPoint:
        return GeoPoint(41.0 + rng.uniform(-0.08, 0.08), 29.0 + rng.uniform(-0.15, 0.15))

    technicians = [
        tech(
            f"T{i}",
            rng.randint(3, 8),
            *rng.sample(skills, rng.randint(1, 2)),
            home=point(),
            shift_start=time(rng.choice((8, 9))),
            shift_end=time(rng.choice((16, 17, 18))),
        )
        for i in range(rng.randint(2, 6))
    ]
    jobs = []
    for i in range(rng.randint(5, 30)):
        start_hour = rng.randint(8, 15)
        window = TimeWindow(at(start_hour), at(start_hour + 2)) if rng.random() < 0.7 else None
        jobs.append(
            job(
                f"J{i}",
                rng.choice(skills),
                location=point(),
                window=window,
                duration_min=rng.choice((30, 45, 60, 90)),
                priority=rng.choice(list(Priority)),
            )
        )

    _plan(jobs, technicians, {}, EARLY)

    _assert_schedule_is_valid(jobs, technicians)


# --- DispatchRun ------------------------------------------------------------------


def test_dispatch_run_starts() -> None:
    run = DispatchRun()
    run.start()
    assert run.status == DispatchRunStatus.RUNNING


def test_dispatch_run_succeeds_with_assignments() -> None:
    # One status assertion per test, each on its own DispatchRun: mypy's literal
    # narrowing does not know run.start()/succeed() mutate run.status, so two
    # checks against it in one function would report a false non-overlapping check.
    run = DispatchRun()
    run.start()
    assignment = Assignment(job_id=tech().id, technician_id=tech().id, scheduled_start=at(9))
    run.succeed([assignment])
    assert run.status == DispatchRunStatus.SUCCEEDED
    assert run.assignments == [assignment]


def test_dispatch_run_failure() -> None:
    run = DispatchRun()
    run.start()
    run.fail("boom")
    assert run.status is DispatchRunStatus.FAILED
    assert run.error == "boom"


def test_dispatch_run_rejects_out_of_order_transitions() -> None:
    run = DispatchRun()
    with pytest.raises(InvalidTransition):
        run.succeed([])  # never started
    with pytest.raises(InvalidTransition):
        run.fail("boom")  # never started
    run.start()
    with pytest.raises(InvalidTransition):
        run.start()  # already running


def test_plan_day_falls_back_to_the_bookings_when_no_first_solution_is_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ortools.constraint_solver import pywrapcp

    from dispatch_engine.domain.optimizer import plan_day

    monkeypatch.setattr(pywrapcp.RoutingModel, "SolveWithParameters", lambda self, params: None)
    t = tech(max_jobs=5)
    booked = job("Booked")
    t.take(booked, at(13), [])
    waiting = job("Waiting", window=TimeWindow(at(9), at(10)))

    visits = plan_day(DAY, [waiting], [t], {t.id: [booked]}, EARLY, solve_seconds=FAST)

    assert [(v.job.id, v.start) for v in visits] == [(waiting.id, at(9))]
