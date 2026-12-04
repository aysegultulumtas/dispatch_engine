from datetime import UTC, date, datetime

from dispatch_engine.demo.seed import JOB_COUNT, build_demo, default_day
from dispatch_engine.domain import OPERATING_TZ, DispatchEngine, booked_by_technician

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
    placed = DispatchEngine().dispatch_all(jobs, technicians, {}, not_before=six_am)
    assert len(placed) >= JOB_COUNT * 0.6  # a busy but workable day, not a trivial one
    for mine in booked_by_technician(jobs).values():
        mine.sort(key=lambda j: j.scheduled_start)  # type: ignore[arg-type,return-value]
        for a, b in zip(mine, mine[1:], strict=False):
            assert a.scheduled_end <= b.scheduled_start  # type: ignore[operator]
        assert all(j.window.contains(j.scheduled_start) for j in mine)  # type: ignore[union-attr,arg-type]


def test_default_day_switches_to_tomorrow_in_the_afternoon() -> None:
    assert default_day(datetime(2026, 12, 7, 6, tzinfo=UTC)) == DAY  # 09:00 local
    assert default_day(datetime(2026, 12, 7, 12, tzinfo=UTC)) == date(2026, 12, 8)  # 15:00 local
