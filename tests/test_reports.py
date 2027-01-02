"""The office's report: what was booked, done and left over a period.

The first tests carry the numbers the web app's own arithmetic gave when it still
added up a downloaded job list (its lib/reports.test.ts): moving the sums to the
server must not change a single one. That the SQL agrees is in test_growth.py."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.domain import (
    Job,
    JobReport,
    JobStatus,
    ReportLine,
    Span,
    Technician,
    TimeWindow,
    last_days,
    local_day,
)
from dispatch_engine.infra.memory import InMemoryRepository

THEN = date(2026, 12, 10)
TODAY = local_day(datetime.now(UTC))
ASKED = datetime(2026, 12, 10, 8, tzinfo=UTC)


def _utc(day: int, hour: int) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=UTC)


async def _example(repo: InMemoryRepository) -> tuple[UUID, UUID, UUID]:
    """The five jobs of the web app's old test, with Ada, Bob and one who left."""
    ada = await repo.add_technician(Technician("Ada", 5, frozenset({"hvac"})))
    bob = await repo.add_technician(Technician("Bob", 5, frozenset({"hvac"})))
    gone = await repo.add_technician(Technician("Gone", 5, frozenset({"hvac"})))
    done, called_off = JobStatus.COMPLETED, JobStatus.CANCELLED

    def job(skill: str, status: JobStatus, who: Technician | None, **fields: Any) -> Job:
        technician_id = who.id if who else None
        return Job(
            "t", skill, status=status, technician_id=technician_id, created_at=ASKED, **fields
        )

    morning = TimeWindow(_utc(11, 6), _utc(11, 9))
    for each in (
        job("hvac", done, ada, scheduled_start=_utc(10, 7), duration_min=90),
        job("plumbing", done, ada, scheduled_start=_utc(10, 9)),
        job("hvac", JobStatus.ASSIGNED, ada, scheduled_start=_utc(11, 7)),
        job("hvac", JobStatus.PENDING, None, window=morning),
        job("hvac", called_off, gone, scheduled_start=_utc(1, 7)),
    ):
        await repo.add_job(each)
    await repo.delete_technician(gone)
    return ada.id, bob.id, gone.id


def _numbers(lines: list[ReportLine]) -> list[tuple[str, int, int, int, int]]:
    return [(x.key, x.jobs, x.completed, x.ahead, x.done_minutes) for x in lines]


async def test_the_numbers_are_the_ones_the_web_app_used_to_work_out() -> None:
    repo = InMemoryRepository()
    ada, bob, gone = await _example(repo)

    report = await repo.job_report(None, THEN)

    totals = report.totals
    assert (totals.jobs, totals.completed, totals.booked, totals.waiting, totals.cancelled) == (
        5,
        2,
        1,
        1,
        1,
    )
    # The whole roster, the idle included, and anyone removed who did work.
    assert _numbers(report.technicians) == [
        (str(ada), 3, 2, 1, 150),
        (str(bob), 0, 0, 0, 0),
        (str(gone), 1, 0, 0, 0),
    ]
    assert [line.name for line in report.technicians] == ["Ada", "Bob", None]
    assert [(line.name, line.jobs) for line in report.skills] == [("hvac", 4), ("plumbing", 1)]


async def test_a_period_ends_on_the_latest_day_with_work_even_after_today() -> None:
    assert last_days(7, date(2026, 12, 11), THEN) == Span(date(2026, 12, 5), date(2026, 12, 11))
    assert last_days(7, None, THEN) == Span(date(2026, 12, 4), THEN)
    assert last_days(30, date(2026, 1, 1), date(2027, 1, 1)) == Span(
        date(2026, 12, 3), date(2027, 1, 1)
    )

    repo = InMemoryRepository()
    await _example(repo)
    week: JobReport = await repo.job_report(7, THEN)
    assert (week.span, week.totals.jobs) == (Span(date(2026, 12, 5), date(2026, 12, 11)), 4)


async def test_customers_are_counted_by_record_or_by_the_name_typed() -> None:
    repo = InMemoryRepository()
    deniz = uuid4()
    for n, (customer_id, name) in enumerate(
        [(deniz, "Deniz"), (deniz, "Deniz Uçar"), (None, "Ece"), (None, None), (None, "")]
    ):
        at = ASKED + timedelta(minutes=n)
        await repo.add_job(
            Job("t", "x", customer_id=customer_id, customer_name=name, created_at=at)
        )
    lines = (await repo.job_report(None, THEN)).customers
    assert [(line.name, line.jobs) for line in lines] == [("Deniz Uçar", 2), ("Ece", 1)]

    for n in range(10):  # only the busiest are listed
        await repo.add_job(Job("t", "x", customer_name=f"Customer {n}", created_at=ASKED))
    assert len((await repo.job_report(None, THEN)).customers) == 8


def test_the_report_and_its_rows_over_http(client: TestClient, repo: InMemoryRepository) -> None:
    asyncio.run(_example(repo))
    everything = client.get("/v1/reports").json()
    assert (everything["first_day"], everything["last_day"]) == (None, None)
    assert everything["totals"] == {
        "jobs": 5,
        "completed": 2,
        "incomplete": {"customer_absent": 0, "awaiting_parts": 0, "return_visit": 0},
        "booked": 1,
        "waiting": 1,
        "cancelled": 1,
    }
    assert everything["skills"][0] == {
        "key": "hvac",
        "name": "hvac",
        "jobs": 4,
        "completed": 1,
        "incomplete": 0,
        "ahead": 2,
        "done_minutes": 90,
    }

    rows = client.get("/v1/reports/jobs").json()
    assert len(rows) == 5
    assert rows[-1] == {
        "day": "2026-12-11",
        "title": "t",
        "skill": "hvac",
        "priority": "normal",
        "status": "assigned",
        "outcome": None,
        "technician": "Ada",
        "customer_name": None,
        "customer_phone": None,
        "address": None,
        "duration_min": 60,
    }
    assert rows[0]["technician"] is None  # who has left since is not on the roster
    some = client.get("/v1/reports/jobs", params={"from": "2026-12-05", "to": "2026-12-10"}).json()
    assert [r["skill"] for r in some] == ["hvac", "plumbing"]


def test_a_week_is_seven_days_up_to_today(client: TestClient) -> None:
    report = client.get("/v1/reports", params={"days": 7}).json()
    assert report["last_day"] == TODAY.isoformat()
    assert report["first_day"] == (TODAY - timedelta(days=6)).isoformat()
    for bad in ("0", "-1", "367", "week"):
        assert client.get("/v1/reports", params={"days": bad}).status_code == 422
    assert client.get("/v1/reports/jobs", params={"from": "0001-01-01"}).status_code == 422


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def test_the_report_is_the_offices(client: TestClient, browser: TestClient) -> None:
    body = {"name": "ada", "max_jobs": 5, "skills": ["hvac"]}
    ada = client.post("/v1/technicians", json=body).json()["id"]
    login = {"email": "ada@pilot.test", "password": "correct horse battery"}
    assert browser.get("/v1/reports").status_code == 401
    assert client.put(f"/v1/technicians/{ada}/login", json=login).status_code == 200
    assert browser.post("/v1/auth/login", json=login).status_code == 200
    assert browser.get("/v1/reports").status_code == 403
    assert browser.get("/v1/reports/jobs").status_code == 403
