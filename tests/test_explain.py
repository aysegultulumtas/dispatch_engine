"""Every unplaced job gets one actionable reason, checked in a fixed order."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from typing import Any
from uuid import UUID

from dispatch_engine.domain import (
    OPERATING_TZ,
    GeoPoint,
    Job,
    Leave,
    Technician,
    TimeWindow,
    UnplacedReason,
    explain_unplaced,
    legs_of,
)

DAY = date(2026, 12, 7)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute), OPERATING_TZ)


SIX = at(6)


def tech(*skills: str, max_jobs: int = 3, **kw: Any) -> Technician:
    return Technician(name="Ada", max_jobs=max_jobs, skills=frozenset(skills or ("x",)), **kw)


def reason(
    job: Job,
    crew: list[Technician],
    booked: Mapping[UUID, Sequence[Job]] | None = None,
    now: datetime = SIX,
) -> UnplacedReason:
    return explain_unplaced(job, crew, booked or {}, now).reason


def test_no_one_has_the_skill() -> None:
    assert reason(Job("J", "solar"), [tech()]) is UnplacedReason.NO_SKILL
    assert reason(Job("J", "x"), [tech(active=False)]) is UnplacedReason.NO_SKILL


def test_window_already_closed() -> None:
    job = Job("J", "x", window=TimeWindow(at(8), at(9)))
    assert reason(job, [tech()], now=at(10)) is UnplacedReason.WINDOW_PASSED


def test_everyone_skilled_is_at_capacity() -> None:
    t = tech(max_jobs=1)
    held = Job("held", "x")
    t.take(held, at(9), [])
    assert reason(Job("J", "x"), [t], {t.id: [held]}) is UnplacedReason.AT_CAPACITY


def test_window_outside_every_shift() -> None:
    job = Job("evening", "x", window=TimeWindow(at(18), at(20)))
    assert (
        reason(job, [tech(shift_start=time(8), shift_end=time(17))])
        is UnplacedReason.OUTSIDE_SHIFTS
    )


def test_day_booked_up_names_the_jobs_holding_the_time() -> None:
    t = tech(max_jobs=5)
    blocker = Job("blocker", "x", duration_min=240)
    t.take(blocker, at(9), [])
    job = Job("J", "x", window=TimeWindow(at(10), at(11)), duration_min=60)
    result = explain_unplaced(job, [t], {t.id: [blocker]}, SIX)
    assert result.reason is UnplacedReason.FULLY_BOOKED
    assert result.blocking_job_ids == (blocker.id,)
    assert "10:00–11:00" in result.detail


def test_legs_start_from_home_each_day_then_chain() -> None:
    home, a, b = GeoPoint(41.0, 29.0), GeoPoint(41.01, 29.0), GeoPoint(41.02, 29.0)
    t = tech(max_jobs=5, home=home)
    first, second = Job("a", "x", location=a), Job("b", "x", location=b)
    t.take(first, at(9), [])
    t.take(second, at(11), [first])
    legs = legs_of([t], {t.id: [second, first]})
    assert legs[first.id].previous_job_id is None and legs[first.id].distance_km > 0
    assert legs[second.id].previous_job_id == first.id


def test_free_on_paper_but_not_fitted_says_so() -> None:
    job = Job("J", "x", window=TimeWindow(at(10), at(11)))
    result = explain_unplaced(job, [tech()], {}, SIX)
    assert result.reason is UnplacedReason.NOT_FITTED
    assert "place it by hand" in result.detail


ALL_DAY = Leave(at(0), at(0) + timedelta(days=1))


def test_only_people_on_leave_could_have_done_it() -> None:
    job = Job("J", "x", window=TimeWindow(at(10), at(11)))
    away = tech(leaves=[ALL_DAY])
    result = explain_unplaced(job, [away], {}, SIX)
    assert result.reason is UnplacedReason.ON_LEAVE
    assert result.detail.startswith("Ada is on leave")
    assert reason(job, [tech(days_off=frozenset({1}))]) is UnplacedReason.ON_LEAVE  # a Monday
    # Nobody's shift reaches the evening, on leave or not: that is the reason then.
    evening = Job("J", "x", window=TimeWindow(at(18), at(20)))
    assert reason(evening, [away]) is UnplacedReason.OUTSIDE_SHIFTS


def test_a_window_inside_the_break_is_outside_working_hours() -> None:
    lunch = tech(break_start=time(12), break_end=time(13))
    job = Job("J", "x", window=TimeWindow(at(12), at(12, 30)))
    assert reason(job, [lunch]) is UnplacedReason.OUTSIDE_SHIFTS


def test_whoever_is_on_leave_is_not_counted_among_the_booked_up() -> None:
    job = Job("J", "x", window=TimeWindow(at(10), at(11)))
    working, away = tech(max_jobs=5), tech(max_jobs=5, leaves=[ALL_DAY])
    blocker = Job("blocker", "x", duration_min=240)
    working.take(blocker, at(9), [])
    result = explain_unplaced(job, [away, working], {working.id: [blocker]}, SIX)
    assert result.reason is UnplacedReason.FULLY_BOOKED
    assert "1 x technician " in result.detail

    full = tech(max_jobs=1)
    held = Job("held", "x")
    full.take(held, at(15), [])
    assert reason(job, [away, full], {full.id: [held]}) is UnplacedReason.AT_CAPACITY
