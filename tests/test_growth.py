"""What must stay true as the history grows: everyday reads leave finished work in
the database, and counts made in SQL say what the plain definition says.

Needs the disposable dispatch_test database (docker compose up -d postgres),
same skip/CI policy as test_postgres_repository.py."""

import copy
import os
import random
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.api.app import create_app
from dispatch_engine.api.deps import get_db_session
from dispatch_engine.api.ratelimit import login_rate_limit, rate_limit
from dispatch_engine.domain import (
    OPEN_STATUSES,
    OPERATING_TZ,
    UNFINISHED_STATUSES,
    Customer,
    Device,
    Job,
    JobStatus,
    Payment,
    PaymentMethod,
    ServiceReport,
    ServiceType,
    Span,
    Technician,
    TimeWindow,
    VisitOutcome,
    local_day,
)
from dispatch_engine.infra.accounts import Account, PostgresAccountStore, Role, hash_password
from dispatch_engine.infra.db import Base
from dispatch_engine.infra.memory import InMemoryRepository
from dispatch_engine.infra.postgres import PostgresRepository

from .conftest import jobs_read

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch_test"
)
TODAY = local_day(datetime.now(UTC))
PASSWORD = "correct horse battery"


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except OSError as exc:
        await engine.dispose()
        if os.environ.get("CI"):
            pytest.fail(f"Postgres required in CI but unreachable: {exc}")
        pytest.skip(f"Postgres not reachable: {exc}")
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def _at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), OPERATING_TZ)


def _finished(technician: Technician, days_ago: int, **fields: Any) -> Job:
    start = _at(TODAY - timedelta(days=days_ago), 10)
    return Job(
        title=f"Done {days_ago} days ago",
        skill="hvac",
        status=JobStatus.COMPLETED,
        technician_id=technician.id,
        scheduled_start=start,
        completed_at=start + timedelta(hours=1),
        created_at=start - timedelta(days=1),
        **fields,
    )


async def test_everyday_requests_leave_the_history_in_the_database(session: AsyncSession) -> None:
    """The team list used to fetch every job each technician ever had, on every
    screen and under the write lock of every booking: 4 seconds at 20,000 jobs."""
    repo = PostgresRepository(session, actor="test")
    ada = await repo.add_technician(Technician("Ada", 5, frozenset({"hvac"})))
    ayse = await repo.add_customer(Customer(name="Ayşe", phone="0532 000 00 01"))
    history = [_finished(ada, days, customer_id=ayse.id) for days in range(2, 7)]
    booked = Job("Booked", "hvac", customer_id=ayse.id, customer_name="Ayşe")
    booked.assign_to(ada.id, _at(TODAY + timedelta(days=1), 9))
    waiting = Job("Waiting", "hvac")
    for job in (*history, booked, waiting):
        await repo.add_job(job)
    await repo.commit()

    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    app.dependency_overrides[login_rate_limit] = lambda: None
    store = PostgresAccountStore(maker)
    app.state.account_store = store
    await store.add(
        Account("ada@pilot.test", "Ada", Role.TECHNICIAN, technician_id=ada.id),
        hash_password(PASSWORD),
    )

    past = {job.id for job in history}
    in_two_days = _at(TODAY + timedelta(days=2), 9).isoformat()
    slot = {"technician_id": str(ada.id), "scheduled_start": in_two_days}
    team = {"name": "Ada", "max_jobs": 6, "skills": ["hvac"]}
    office = [
        ("GET", "/v1/technicians", None),
        ("GET", f"/v1/jobs?day={TODAY}", None),
        ("PUT", f"/v1/technicians/{ada.id}", team),
        ("PUT", f"/v1/customers/{ayse.id}", {"name": "Ayşe K.", "phone": "0532 000 00 02"}),
        ("POST", "/v1/jobs", {"title": "New", "skill": "HVAC"}),
        ("POST", f"/v1/jobs/{waiting.id}/assign", slot),
        ("DELETE", f"/v1/customers/{ayse.id}", None),
        ("DELETE", f"/v1/technicians/{ada.id}", None),
    ]
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="https://test", headers={"X-API-Key": "test-key"}
    ) as client:
        for method, url, body in office:
            with jobs_read() as seen:
                r = await client.request(method, url, json=body)
            # 409: both have work ahead, so neither is removed.
            assert r.status_code in (200, 201, 409), r.text
            assert not seen & past, f"{method} {url} read finished jobs"

    async with AsyncClient(transport=transport, base_url="https://test") as phone:
        login = {"email": "ada@pilot.test", "password": PASSWORD}
        assert (await phone.post("/v1/auth/login", json=login)).status_code == 200
        with jobs_read() as seen:
            mine = (await phone.get("/v1/me/jobs")).json()
        assert [j["title"] for j in mine] == ["Booked", "Waiting"]
        assert not seen & past

        # On the way, the arrival told to the customer is worked out from the day's jobs.
        step = await phone.post(f"/v1/jobs/{booked.id}/transition", json={"to": "en_route"})
        assert step.status_code == 200
        with jobs_read() as seen:
            [driving, _] = (await phone.get("/v1/me/jobs")).json()
        assert driving["message"]["kind"] == "on_the_way"
        assert not seen & past


FIRST = ("Çiğdem", "Cem", "Işıl", "İpek", "Şule", "Selin", "Ömer", "Osman", "Ünal", "Umut", "Kâzım")
LAST = ("Kaya", "Çelik", "Işık", "Şahin", "Öztürk")
STREETS = ("Çankaya Sk.", "Moda Cd.", "Gül Sk.", "100% Plaza", "Alt_Geçit")


async def _same_history(repos: tuple[InMemoryRepository, PostgresRepository]) -> list[Technician]:
    """The same made-up year in both: linked, typed-in and nameless customers,
    waiting, booked, finished, cancelled and removed jobs, visits that did not
    finish the work, part payments."""
    rng = random.Random(31)
    team = [Technician(name, 9, frozenset({"hvac"})) for name in ("Zeki", "Çınar", "Cansu", "İdil")]
    customers = [
        Customer(
            name=f"{rng.choice(FIRST)} {rng.choice(LAST)}",
            phone=rng.choice((None, f"+90 532 {rng.randint(100, 999)} {rng.randint(10, 99)} 07")),
            address=rng.choice((None, f"{rng.choice(STREETS)} No:{rng.randint(1, 99)}")),
        )
        for _ in range(40)
    ]
    jobs: list[tuple[Job, Payment | None]] = []
    for n in range(400):
        created = datetime.now(UTC) - timedelta(days=rng.randint(0, 60), seconds=n)
        status = rng.choice([*JobStatus, JobStatus.COMPLETED, JobStatus.COMPLETED])
        linked = rng.choice([None, *customers])
        name = linked.name if linked else rng.choice((None, "", "Ali Kaya", "Veli Işık"))
        window = None
        if rng.random() < 0.4:
            opens = _at(TODAY + timedelta(days=rng.randint(-50, 9)), rng.randint(0, 20))
            window = TimeWindow(opens, opens + timedelta(hours=3))
        job = Job(
            title=f"Job {n}",
            skill=rng.choice(("hvac", "klima", "çatı")),
            duration_min=rng.choice((30, 60, 90)),
            window=window,
            customer_id=linked.id if linked else None,
            customer_name=name and name.replace("Kaya", rng.choice(("Kaya", "Demir"))),
            status=status,
            created_at=created,
        )
        payment = None
        if status is not JobStatus.PENDING:
            job.technician_id = rng.choice(team).id
            # Around midnight too: the day is Istanbul's, not UTC's.
            start = _at(TODAY + timedelta(days=rng.randint(-50, 9)), rng.randint(0, 23))
            job.scheduled_start = start
            if status is JobStatus.COMPLETED:
                job.outcome = (None, None, *VisitOutcome)[n % 5]
            if status in (JobStatus.ON_SITE, JobStatus.COMPLETED) and rng.random() < 0.8:
                job.report = ServiceReport("Done", fee_kurus=rng.choice((None, 0, 1000, 2500)))
                if job.balance_kurus and rng.random() < 0.6:
                    amount = rng.choice((500, job.balance_kurus))
                    job.paid_kurus = amount
                    day = TODAY - timedelta(days=rng.randint(0, 45))
                    payment = Payment(job.id, amount, rng.choice([*PaymentMethod]), day, "test")
        jobs.append((job, payment))
    for days in range(-8, 3):  # on the stroke of midnight: which day is it?
        job = Job(f"Job {400 + days}", "hvac", created_at=datetime.now(UTC))
        job.assign_to(team[1].id, _at(TODAY + timedelta(days=days), 0))
        jobs.append((job, None))
    devices = [
        Device(rng.choice(customers).id, f"Device {n}", "hvac", next_due_on=due)
        for n in range(60)
        for due in [rng.choice((None, TODAY + timedelta(days=rng.randint(-5, 40))))]
    ]
    services = [ServiceType(f"Type {s}", s) for s in ("petek", "hvac", "Çatı", "montaj")]
    for repo in repos:
        for service in services:
            await repo.add_service_type(copy.deepcopy(service))
        await repo.delete_service_type(copy.deepcopy(services[3]))
        for technician in team:
            await repo.add_technician(copy.deepcopy(technician))
        for customer in customers:
            await repo.add_customer(copy.deepcopy(customer))
        for device in devices:
            await repo.add_device(copy.deepcopy(device))
        for job, payment in copy.deepcopy(jobs):
            await repo.add_job(job)
            if payment:
                await repo.add_payment(job, payment)
            if job.status is JobStatus.CANCELLED and int(job.title[4:]) % 3 == 0:
                await repo.delete_job(job)
        await repo.delete_technician(copy.deepcopy(team[0]))  # did work, then left
        newcomer = Technician("Never worked", 1, frozenset({"hvac"}))
        await repo.add_technician(newcomer)
        await repo.delete_technician(newcomer)
        await repo.delete_customer(copy.deepcopy(customers[0]))
        await repo.commit()
    return team


async def test_the_database_counts_like_the_plain_definition(session: AsyncSession) -> None:
    """InMemoryRepository spells the reports, filters and orders out over plain
    objects (the report is the web app's old arithmetic, line for line). The SQL
    must give the same answers on the same made-up year."""
    plain, stored = InMemoryRepository(), PostgresRepository(session, actor="test")
    team = await _same_history((plain, stored))

    for days in (7, 30, None):
        expected = await plain.job_report(days, TODAY)
        assert await stored.job_report(days, TODAY) == expected
        assert expected.totals.jobs > 40  # the comparison has something to compare
        assert expected.totals.completed and all(expected.totals.incomplete.values())
        rows = [await repo.list_report_rows(expected.span) for repo in (plain, stored)]
        assert rows[0] == rows[1]
        assert len(rows[0]) == expected.totals.jobs

    linked = next(j.customer_id for j in await plain.list_jobs() if j.customer_id)
    week = Span(TODAY - timedelta(days=6), TODAY)
    filters: tuple[dict[str, Any], ...] = (
        {},
        {"status": [JobStatus.PENDING]},
        {"status": OPEN_STATUSES, "technician_id": team[1].id},
        {"status": UNFINISHED_STATUSES, "customer_id": linked},
        {"span": week},
        {"span": Span(first=TODAY)},
        {"span": Span(last=TODAY), "technician_id": team[2].id},
        {"unpaid": True},
        {"latest": True},
        {"latest": True, "customer_id": linked, "limit": 3},
        {"latest": True, "unpaid": True},
        {"status": []},
    )
    for wanted in filters:
        listed = [[j.id for j in await repo.list_jobs(**wanted)] for repo in (plain, stored)]
        assert listed[0] == listed[1], wanted
        assert listed[0] or wanted.get("status") == [], f"{wanted} matched nothing"

    middle = (await plain.list_jobs(latest=True))[200]
    after = (middle.when, middle.id)
    pages = [await repo.list_jobs(50, after, latest=True) for repo in (plain, stored)]
    assert [j.id for j in pages[0]] == [j.id for j in pages[1]]
    assert len(pages[0]) == 50 and max(j.when for j in pages[0]) <= middle.when

    # The team's own first, then what is offered, then what is owned or waiting.
    # "montaj" went with the service type that had it.
    skills = [await repo.list_skills() for repo in (plain, stored)]
    assert skills[0] == skills[1]
    assert skills[0][0] == "hvac" and {"petek", "Çatı", "çatı"} < set(skills[0])
    assert "montaj" not in skills[0]
    assert await plain.list_service_types() == await stored.list_service_types()

    typed = ("", "cigdem", "ÇİĞDEM kaya", "isik", "kazim", "kaya", "100% pl", "no:7", "%", "zzz")
    for q in (*typed, "0532", "(0532) 1", "07"):
        found = [await repo.list_customers(q=q) for repo in (plain, stored)]
        assert [c.name for c in found[0]] == [c.name for c in found[1]], q
        ids = [c.id for c in found[0]]
        assert await plain.tally_customers(ids) == await stored.tally_customers(ids)

    for since in (TODAY, TODAY - timedelta(days=29)):
        assert await plain.money_summary(since) == await stored.money_summary(since)
        paid = [[p.id for p in await repo.list_payments(since)] for repo in (plain, stored)]
        assert paid[0] == paid[1]
    by = TODAY + timedelta(days=30)
    due = [[d.id for d, _ in await repo.list_due_devices(by)] for repo in (plain, stored)]
    assert due[0] == due[1] != []
