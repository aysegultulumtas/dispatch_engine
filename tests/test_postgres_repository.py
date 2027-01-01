"""Integration tests against a real Postgres (docker compose up -d postgres).
Skipped automatically if the DB is unreachable — except in CI (CI=true), where a
missing database is a broken pipeline, not a reason to report green.

Runs against a dedicated "dispatch_test" database (created by
docker/init-test-db.sql), never the dev "dispatch" DB — create_all/drop_all here
must not touch data a developer is poking at through the running app."""

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.api.app import create_app
from dispatch_engine.api.deps import get_db_session
from dispatch_engine.api.ratelimit import rate_limit
from dispatch_engine.domain import (
    OPERATING_TZ,
    Assignment,
    Company,
    Customer,
    Device,
    DispatchRun,
    GeoPoint,
    Job,
    JobEventKind,
    JobStatus,
    Leave,
    MessageKind,
    Payment,
    PaymentMethod,
    Priority,
    RunReport,
    ServiceReport,
    ServiceType,
    Technician,
    TimeWindow,
    Unplaced,
    UnplacedReason,
    VisitOutcome,
    day_bounds,
    local_day,
)
from dispatch_engine.infra.accounts import (
    Account,
    EmailTaken,
    PostgresAccountStore,
    Role,
    hash_password,
)
from dispatch_engine.infra.db import Base
from dispatch_engine.infra.idempotency import PostgresIdempotencyStore
from dispatch_engine.infra.orm import JobRow, LeaveRow
from dispatch_engine.infra.postgres import PostgresRepository

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch_test"
)
IN_CI = bool(os.environ.get("CI"))
DAY = date(2026, 12, 7)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute), OPERATING_TZ)


def _unreachable(reason: str) -> None:
    if IN_CI:
        pytest.fail(f"Postgres required in CI but unreachable: {reason}")
    pytest.skip(f"Postgres not reachable: {reason}")


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    # NullPool: a fresh connection per checkout, never reused across pytest-asyncio's
    # per-test event loops (a pooled connection tied to a dead loop breaks asyncpg).
    test_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except OSError as exc:
        await test_engine.dispose()
        _unreachable(str(exc))

    session_maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with session_maker() as s:
        yield s

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await test_engine.dispose()


async def test_add_and_get_technician(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    tech = Technician(name="Ahmet", max_jobs=2, skills=frozenset({"elektrik"}))
    await repo.add_technician(tech)

    fetched = await repo.get_technician(tech.id)

    assert fetched is not None
    assert fetched.name == "Ahmet"
    assert fetched.skills == frozenset({"elektrik"})
    assert fetched.job_ids == []


async def test_one_to_many_job_assignment_persists(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    tech_in = Technician(name="Ayşe", max_jobs=3, skills=frozenset({"tesisat"}))
    tech = await repo.add_technician(tech_in)
    job1 = await repo.add_job(Job(title="Musluk tamiri", skill="tesisat"))
    job2 = await repo.add_job(Job(title="Boru değişimi", skill="tesisat"))

    tech.take(job1, at(9), [])
    tech.take(job2, at(11), [job1])
    await repo.update_job(job1)
    await repo.update_job(job2)
    await repo.commit()

    reloaded = await repo.get_technician(tech.id)

    assert reloaded is not None
    assert set(reloaded.job_ids) == {job1.id, job2.id}
    assert reloaded.load == 2


async def test_completed_job_no_longer_counts_toward_load(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    tech_in = Technician(name="Mert", max_jobs=1, skills=frozenset({"boya"}))
    tech = await repo.add_technician(tech_in)
    job = await repo.add_job(Job(title="Duvar boyama", skill="boya"))

    tech.take(job, at(9), [])
    await repo.update_job(job)
    job.transition_to(JobStatus.COMPLETED)
    await repo.update_job(job)
    await repo.commit()

    reloaded = await repo.get_technician(tech.id)
    reloaded_job = await repo.get_job(job.id)

    assert reloaded is not None
    assert reloaded.load == 0
    assert reloaded_job is not None
    assert reloaded_job.status == JobStatus.COMPLETED


async def test_scheduling_fields_round_trip(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    tech = await repo.add_technician(
        Technician(
            name="Ada",
            max_jobs=4,
            skills=frozenset({"hvac"}),
            home=GeoPoint(41.0, 29.0),
            shift_start=time(9),
            shift_end=time(18),
        )
    )
    job = await repo.add_job(
        Job(
            title="Boiler service",
            skill="hvac",
            priority=Priority.URGENT,
            duration_min=45,
            window=TimeWindow(at(10), at(12)),
            location=GeoPoint(41.01, 29.02),
            address="Moda Cd. 12, Kadıköy",
            customer_name="Deniz K.",
            customer_phone="+90 000 555 01 01",
            notes="Ring twice",
        )
    )
    tech.take(job, at(10, 30), [])
    await repo.update_job(job)
    await repo.commit()

    stored_tech = await repo.get_technician(tech.id)
    stored = await repo.get_job(job.id)
    assert stored_tech is not None and stored is not None
    assert (stored_tech.home, stored_tech.shift_start, stored_tech.shift_end) == (
        GeoPoint(41.0, 29.0),
        time(9),
        time(18),
    )
    assert stored.window == TimeWindow(at(10), at(12))
    assert (stored.priority, stored.duration_min, stored.location) == (
        Priority.URGENT,
        45,
        GeoPoint(41.01, 29.02),
    )
    assert (stored.scheduled_start, stored.technician_id) == (at(10, 30), tech.id)
    assert [j.id for j in await repo.list_open_jobs()] == [job.id]


async def test_list_returns_everything_added(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    t1 = await repo.add_technician(Technician(name="A", max_jobs=1, skills=frozenset({"x"})))
    t2 = await repo.add_technician(Technician(name="B", max_jobs=1, skills=frozenset({"y"})))
    j1 = await repo.add_job(Job(title="J1", skill="x"))
    j2 = await repo.add_job(Job(title="J2", skill="y"))

    assert {t.id for t in await repo.list_technicians()} == {t1.id, t2.id}
    assert {j.id for j in await repo.list_jobs()} == {j1.id, j2.id}


def test_ready_endpoint_reports_database_and_redis_reachable() -> None:
    # Goes through the app's own engine/redis connection (DATABASE_URL, REDIS_URL),
    # the same path the container healthcheck uses.
    with TestClient(create_app()) as client:
        r = client.get("/ready")
    if r.status_code == 503:
        _unreachable(str(r.json()))
    assert r.status_code == 200
    assert r.json() == {"status": "ready"}


async def test_idempotency_reservation_is_first_writer_wins(session: AsyncSession) -> None:
    # Same table, own transactions: the store gets a session maker, not the test session.
    store = PostgresIdempotencyStore(async_sessionmaker(session.bind, expire_on_commit=False))

    assert await store.reserve("k", "h1") is None
    taken = await store.reserve("k", "h1")  # second INSERT hits the PK → IntegrityError path
    assert taken is not None
    assert taken.status_code is None  # still "in progress"

    await store.complete("k", 201, {"id": "x"})
    replay = await store.reserve("k", "h1")
    assert replay is not None
    assert (replay.status_code, replay.response_body) == (201, {"id": "x"})

    await store.release("k")
    assert await store.reserve("k", "h2") is None
    assert await store.purge_expired(datetime.now(UTC) + timedelta(seconds=1)) == 1


async def test_keyset_pagination_orders_by_created_at_then_id(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    jobs = [await repo.add_job(Job(title=f"J{i}", skill="x")) for i in range(3)]
    expected = [j.id for j in sorted(jobs, key=lambda j: (j.created_at, j.id))]

    first = await repo.list_jobs(limit=2)
    rest = await repo.list_jobs(limit=2, after=(first[-1].created_at, first[-1].id))

    assert [j.id for j in first] == expected[:2]
    assert [j.id for j in rest] == expected[2:]  # the row-value comparison resumes past the cursor


async def test_update_job_appends_an_event_per_status_or_schedule_change(
    session: AsyncSession,
) -> None:
    repo = PostgresRepository(session, actor="api")
    tech = await repo.add_technician(Technician(name="Ada", max_jobs=1, skills=frozenset({"x"})))
    job = await repo.add_job(Job(title="J", skill="x"))

    await repo.update_job(job)  # no change → no row
    tech.take(job, at(9), [])
    await repo.update_job(job)
    tech.take(job, at(11), [job])  # moved: same status, new time
    await repo.update_job(job)
    job.transition_to(JobStatus.COMPLETED)
    await repo.update_job(job)
    await repo.commit()

    events = await repo.list_job_events(job.id)
    assert [(e.kind, e.from_status, e.to_status, e.scheduled_start) for e in events] == [
        (JobEventKind.CREATED, JobStatus.PENDING, JobStatus.PENDING, None),
        (JobEventKind.STATUS_CHANGED, JobStatus.PENDING, JobStatus.ASSIGNED, at(9)),
        (JobEventKind.RESCHEDULED, JobStatus.ASSIGNED, JobStatus.ASSIGNED, at(11)),
        (JobEventKind.STATUS_CHANGED, JobStatus.ASSIGNED, JobStatus.COMPLETED, at(11)),
    ]
    assert {e.actor for e in events} == {"api"}


async def test_concurrent_assignments_cannot_double_book_a_technician(
    session: AsyncSession,
) -> None:
    """Two dispatchers drop two jobs on the same technician's same hour at the
    same moment. Without the row lock both requests would read an empty
    schedule and both succeed; with it the second one sees the first and loses."""
    repo = PostgresRepository(session, actor="test")
    tech = await repo.add_technician(Technician(name="Ada", max_jobs=5, skills=frozenset({"x"})))
    first = await repo.add_job(Job(title="First", skill="x"))
    second = await repo.add_job(Job(title="Second", skill="x"))
    await repo.commit()

    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    tomorrow_nine = datetime.combine(
        datetime.now(OPERATING_TZ).date() + timedelta(days=1), time(9), OPERATING_TZ
    )
    body = {"technician_id": str(tech.id), "scheduled_start": tomorrow_nine.isoformat()}
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        responses = await asyncio.gather(
            client.post(f"/v1/jobs/{first.id}/assign", json=body),
            client.post(f"/v1/jobs/{second.id}/assign", json=body),
        )

    assert sorted(r.status_code for r in responses) == [200, 409]
    loser = next(r for r in responses if r.status_code == 409)
    assert loser.json()["code"] == "schedule_conflict"
    open_jobs = await PostgresRepository(session, actor="test").list_open_jobs()
    assert len(open_jobs) == 1


async def test_two_imports_at_once_add_each_customer_once(session: AsyncSession) -> None:
    """Both read the customer list before adding to it: without the write lock
    both would find it empty and add the same rows."""
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    rows = "".join(f"Müşteri {i};0532 000 00 {i:02d}\n" for i in range(20))
    file = f"Ad;Telefon\n{rows}".encode()
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        responses = await asyncio.gather(
            client.post("/v1/customers/import", content=file),
            client.post("/v1/customers/import", content=file),
        )

    assert sorted(r.json()["added"] for r in responses) == [0, 20]
    customers = await PostgresRepository(session, actor="test").list_customers()
    assert len(customers) == 20

    owners = "".join(f"Müşteri {i};Kombi;kombi\n" for i in range(20))
    devices = f"Ad;Cihaz;Tür\n{owners}".encode()
    async with AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        responses = await asyncio.gather(
            client.post("/v1/devices/import", content=devices),
            client.post("/v1/devices/import", content=devices),
        )

    assert sorted(r.json()["added"] for r in responses) == [0, 20]
    assert len(await PostgresRepository(session, actor="test").list_devices()) == 20


async def test_account_store_sessions_expire_and_close(session: AsyncSession) -> None:
    store = PostgresAccountStore(async_sessionmaker(session.bind, expire_on_commit=False))
    person = await store.add(
        Account(email="Ops@Example.com", name="Ops", role=Role.DISPATCHER), hash_password("pw-123")
    )
    assert await store.authenticate("ops@example.com", "wrong") is None
    signed_in = await store.authenticate("OPS@example.com", "pw-123")
    assert signed_in is not None and signed_in.id == person.id

    token = await store.open_session(person)
    assert (await store.account_for(token)) == person
    assert await store.account_for("forged-token") is None
    assert await store.purge_expired_sessions(datetime.now(UTC)) == 0
    assert await store.purge_expired_sessions(datetime.now(UTC) + timedelta(days=1)) == 1
    assert await store.account_for(token) is None


async def test_change_feed_orders_by_seq_and_scopes_to_a_technician(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="api")
    ada = await repo.add_technician(Technician(name="Ada", max_jobs=3, skills=frozenset({"x"})))
    bob = await repo.add_technician(Technician(name="Bob", max_jobs=3, skills=frozenset({"x"})))
    job = await repo.add_job(Job(title="J", skill="x"))
    other = await repo.add_job(Job(title="K", skill="x"))
    ada.take(job, at(9), [])
    await repo.update_job(job)
    bob.take(other, at(9), [])
    await repo.update_job(other)
    bob.take(job, at(13), [other])  # moved from Ada to Bob in the same unit of work
    await repo.update_job(job)
    await repo.commit()

    everything = await repo.list_job_events_after(0, 10)
    assert [e.seq for e in everything] == sorted(e.seq for e in everything)
    assert await repo.latest_job_event_seq() == everything[-1].seq
    adas = await repo.list_job_events_after(0, 10, technician_id=ada.id)
    assert [(e.job_id, e.from_technician_id, e.technician_id) for e in adas] == [
        (job.id, None, ada.id),
        (job.id, ada.id, bob.id),
    ]
    assert await repo.list_job_events_after(everything[-1].seq, 10) == []


async def test_change_feed_misses_no_event_when_writers_commit_out_of_order(
    session: AsyncSession,
) -> None:
    """seq is drawn when the event row is inserted, not when its transaction
    commits. If a later writer could commit first, a feed that had moved its
    cursor past the later seq would never see the earlier one."""
    repo = PostgresRepository(session, actor="test")
    first = await repo.add_job(Job(title="First", skill="x"))
    second = await repo.add_job(Job(title="Second", skill="x"))
    await repo.commit()
    feed = PostgresRepository(session, actor="feed")
    cursor = await feed.latest_job_event_seq()
    await feed.commit()

    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def cancel(repo: PostgresRepository, job_id: UUID) -> None:
        job = await repo.get_job(job_id, for_update=True)
        assert job is not None
        job.transition_to(JobStatus.CANCELLED)
        await repo.update_job(job)

    async with maker() as early_session:
        early = PostgresRepository(early_session, actor="early")
        await cancel(early, first.id)
        await early_session.flush()  # its event now holds the lower seq, uncommitted

        async def later_writer() -> None:
            async with maker() as later_session:
                later = PostgresRepository(later_session, actor="later")
                await cancel(later, second.id)
                await later.commit()

        later_done = asyncio.create_task(later_writer())
        await asyncio.wait({later_done}, timeout=0.5)  # let it commit first, if it can
        seen = await feed.list_job_events_after(cursor, 10)
        await feed.commit()
        cursor = max((e.seq for e in seen), default=cursor)
        await early.commit()
        await later_done

    seen += await feed.list_job_events_after(cursor, 10)
    assert sorted(e.job_id for e in seen) == sorted([first.id, second.id])


async def test_day_filter_matches_local_midnights(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    tech = await repo.add_technician(
        Technician(
            name="Ada",
            max_jobs=5,
            skills=frozenset({"x"}),
            shift_start=time(0, 5),
            shift_end=time(23, 55),
        )
    )
    pending = await repo.add_job(Job(title="queue", skill="x"))
    late = Job(title="23:30", skill="x", duration_min=20)
    early_next = Job(title="00:30 next day", skill="x", duration_min=20)
    for job in (late, early_next):
        await repo.add_job(job)
    tech.take(late, at(23, 30), [])
    await repo.update_job(late)
    tech.take(early_next, at(23, 30) + timedelta(hours=1), [late])
    await repo.update_job(early_next)
    await repo.commit()

    listed = await repo.list_jobs(day=day_bounds(DAY))
    assert {j.title for j in listed} == {pending.title, late.title}


async def test_audit_names_the_caller_and_keeps_notes(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    tech = await repo.add_technician(Technician(name="Ada", max_jobs=3, skills=frozenset({"x"})))
    job = await repo.add_job(Job(title="J", skill="x"))
    await repo.commit()

    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    tomorrow_nine = datetime.combine(
        datetime.now(OPERATING_TZ).date() + timedelta(days=1), time(9), OPERATING_TZ
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-API-Key": "test-key"},
    ) as client:
        await client.post(
            f"/v1/jobs/{job.id}/assign",
            json={"technician_id": str(tech.id), "scheduled_start": tomorrow_nine.isoformat()},
        )
        note = await client.post(f"/v1/jobs/{job.id}/notes", json={"text": "gate code 4512"})
        assert note.status_code == 201
        opened = await client.post(f"/v1/jobs/{job.id}/messages", json={"kind": "appointment"})
        assert opened.status_code == 201

    events = await PostgresRepository(session, actor="test").list_job_events(job.id)
    assert [(e.kind, e.actor, e.note) for e in events] == [
        (JobEventKind.CREATED, "test", None),
        (JobEventKind.STATUS_CHANGED, "api-key", None),
        (JobEventKind.NOTE_ADDED, "api-key", "gate code 4512"),
        (JobEventKind.MESSAGE_OPENED, "api-key", "appointment"),
    ]
    assert events[0].seq < events[1].seq < events[2].seq < events[3].seq


async def test_run_report_and_legs_round_trip(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    run = await repo.add_dispatch_run(DispatchRun())
    run.start()
    job_id, tech_id, blocker = uuid4(), uuid4(), uuid4()
    report = RunReport(
        considered=3,
        drive_minutes=40,
        drive_km=12.5,
        baseline_placed=1,
        baseline_drive_minutes=70,
        baseline_drive_km=21.0,
        unplaced=[Unplaced(uuid4(), UnplacedReason.FULLY_BOOKED, "booked up", (blocker,))],
    )
    run.succeed([Assignment(job_id, tech_id, at(9), 15, 4.2, None)], report)
    await repo.update_dispatch_run(run)
    await repo.commit()

    stored = await repo.get_dispatch_run(run.id)
    assert stored is not None
    assert stored.report == report
    assert stored.assignments == [Assignment(job_id, tech_id, at(9), 15, 4.2, None)]
    assert [r.id for r in await repo.list_dispatch_runs(5)] == [run.id]


async def test_removed_rows_vanish_from_every_read_but_keep_their_history(
    session: AsyncSession,
) -> None:
    repo = PostgresRepository(session, actor="test")
    ada = await repo.add_technician(Technician("Ada", 2, frozenset({"hvac"})))
    job = await repo.add_job(Job("Boiler", "hvac"))
    await repo.commit()
    store = PostgresAccountStore(async_sessionmaker(session.bind, expire_on_commit=False))
    account = Account(
        email="ada@example.com", name="Ada", role=Role.TECHNICIAN, technician_id=ada.id
    )
    await store.add(account, hash_password("correct horse battery"))
    token = await store.open_session(account)
    assert await store.account_for(token) is not None

    job.title = "Boiler repair"
    await repo.update_job(job)
    await repo.commit()
    await repo.delete_job(job)
    await repo.delete_technician(ada)
    await repo.commit()

    assert await repo.get_job(job.id) is None
    assert await repo.get_job(job.id, for_update=True) is None
    assert await repo.list_jobs() == []
    assert await repo.list_jobs(day=day_bounds(DAY)) == []
    assert await repo.get_technician(ada.id) is None
    assert await repo.list_technicians() == []
    kinds = [e.kind for e in await repo.list_job_events(job.id)]
    assert kinds == [JobEventKind.CREATED, JobEventKind.EDITED, JobEventKind.DELETED]
    assert await store.account_for(token) is None  # signed out with the record


async def test_a_technician_and_their_sign_in_go_together_or_not_at_all(
    session: AsyncSession,
) -> None:
    """These were two transactions. When the second one failed, someone already
    off the roster could go on signing in."""
    repo = PostgresRepository(session, actor="test")
    ada = await repo.add_technician(Technician("Ada", 2, frozenset({"hvac"})))
    await repo.commit()
    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    store = PostgresAccountStore(maker)
    login = ("ada@pilot.test", "correct horse battery")
    await store.set_technician_login(ada.id, login[0], "Ada", hash_password(login[1]))

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    app.state.account_store = store
    # The database refuses to change accounts, as it would when the connection is lost.
    refuse = """CREATE OR REPLACE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql
        AS $$ BEGIN RAISE EXCEPTION 'accounts cannot be changed'; END $$"""
    await session.execute(text(refuse))
    await session.execute(
        text("CREATE TRIGGER refuse BEFORE UPDATE ON users EXECUTE FUNCTION refuse()")
    )
    await session.commit()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        assert (await client.delete(f"/v1/technicians/{ada.id}")).status_code == 500
        still = [t["name"] for t in (await client.get("/v1/technicians")).json()]
        assert (still, await store.authenticate(*login) is not None) == (["Ada"], True)

        await session.execute(text("DROP FUNCTION refuse() CASCADE"))
        await session.commit()
        assert (await client.delete(f"/v1/technicians/{ada.id}")).status_code == 204
        assert (await client.get("/v1/technicians")).json() == []
    assert await store.authenticate(*login) is None


async def test_customers_are_stored_linked_to_jobs_and_soft_deleted(
    session: AsyncSession,
) -> None:
    repo = PostgresRepository(session, actor="test")
    home = GeoPoint(41.0, 29.0)
    customer = await repo.add_customer(Customer(name="Deniz", phone="1", location=home))
    job = await repo.add_job(Job(title="t", skill="hvac", customer_id=customer.id))
    await repo.commit()

    stored = await repo.get_customer(customer.id, for_update=True)
    assert stored is not None
    assert (stored.name, stored.phone, stored.location) == ("Deniz", "1", home)
    assert [j.id for j in await repo.list_jobs(customer_id=customer.id)] == [job.id]

    await repo.delete_customer(stored)
    await repo.commit()
    assert await repo.get_customer(customer.id) is None
    assert await repo.list_customers() == []
    kept = await repo.get_job(job.id)
    assert kept is not None and kept.customer_id == customer.id


async def test_account_store_gives_and_resets_a_technicians_sign_in(
    session: AsyncSession,
) -> None:
    repo = PostgresRepository(session, actor="test")
    hvac = frozenset({"hvac"})
    ada = await repo.add_technician(Technician(name="ada", max_jobs=1, skills=hvac))
    bob = await repo.add_technician(Technician(name="bob", max_jobs=1, skills=hvac))
    await repo.commit()
    store = PostgresAccountStore(async_sessionmaker(session.bind, expire_on_commit=False))
    first, second = "correct horse battery", "staple battery horse"

    await store.set_technician_login(ada.id, "Ada@Pilot.test", "ada", hash_password(first))
    account = await store.authenticate("ada@pilot.test", first)
    assert account is not None and account.technician_id == ada.id
    token = await store.open_session(account)
    with pytest.raises(EmailTaken):
        await store.set_technician_login(bob.id, "ada@pilot.test", "bob", hash_password(first))

    # A reset ends the session; a password change keeps the one it came from.
    await store.set_technician_login(ada.id, "ada@pilot.test", "ada", hash_password(second))
    assert await store.account_for(token) is None
    kept, other = await store.open_session(account), await store.open_session(account)
    await store.set_password(account.id, hash_password(first), keep_token=kept)
    assert await store.account_for(kept) is not None
    assert await store.account_for(other) is None

    # A removed technician's address can be given to someone else.
    await repo.delete_technician(ada)
    await repo.commit()
    assert await store.login_email(ada.id) is None
    await store.set_technician_login(bob.id, "ada@pilot.test", "bob", hash_password(second))
    assert await store.login_email(bob.id) == "ada@pilot.test"


async def test_service_reports_and_company_details_are_stored(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    tech = await repo.add_technician(Technician("Selin", 3, frozenset({"hvac"})))
    job = await repo.add_job(Job(title="No heat", skill="hvac"))
    tech.take(job, at(9), [])
    await repo.update_job(job)
    job.transition_to(JobStatus.EN_ROUTE)
    job.transition_to(JobStatus.ON_SITE)
    await repo.update_job(job)

    job.file_report(ServiceReport("Cleaned the burner", "Baymak", fee_kurus=125_000))
    await repo.update_job(job)
    job.transition_to(JobStatus.COMPLETED)
    await repo.update_job(job)
    assert await repo.get_company() is None
    await repo.save_company(Company(name="Ada Klima", phone="0312 000 00 00"))
    await repo.save_company(Company(name="Ada Klima Ltd"))
    await repo.commit()

    stored = await repo.get_job(job.id)
    assert stored is not None
    assert (stored.report, stored.completed_at) == (job.report, job.completed_at)
    assert await repo.get_company() == Company(name="Ada Klima Ltd")
    kinds = [e.kind for e in await repo.list_job_events(job.id)]
    assert kinds.count(JobEventKind.REPORTED) == 1


async def test_opened_messages_and_the_firms_wording_are_stored(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="elif@firma.test")
    job = await repo.add_job(Job(title="No heat", skill="hvac"))
    opened = await repo.add_message_opened(job, MessageKind.APPOINTMENT)
    own = {MessageKind.DONE: "Bitti, sayın {müşteri}"}
    await repo.save_company(Company(name="Ada Klima", messages=own))
    await repo.commit()

    assert (opened.kind, opened.note) == (JobEventKind.MESSAGE_OPENED, "appointment")
    assert (opened.actor, opened.to_status) == ("elif@firma.test", JobStatus.PENDING)
    assert (await repo.list_job_events(job.id))[-1] == opened
    assert await repo.list_job_events_after(opened.seq - 1, 10) == [opened]  # the live feed
    assert await repo.get_company() == Company(name="Ada Klima", messages=own)
    await repo.save_company(Company(name="Ada Klima"))
    await repo.commit()
    assert await repo.get_company() == Company(name="Ada Klima")


async def test_service_types_and_the_quoted_fee_are_stored(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    wanted = ("Şofben tamiri", "Çatı kontrolü", "Su kaçağı")
    types = [ServiceType(name, "tesisat", 90, 75_000) for name in wanted]
    for service in types:
        await repo.add_service_type(service)
    job = await repo.add_job(Job(title="Su kaçağı", skill="tesisat", quoted_fee_kurus=75_000))
    await repo.commit()

    by_name = [types[1], types[2], types[0]]
    assert await repo.list_service_types() == by_name
    assert await repo.list_service_types(1, (by_name[0].name, by_name[0].id)) == [by_name[1]]
    assert await repo.get_service_type(types[0].id) == types[0]
    stored = await repo.get_job(job.id)
    assert stored is not None and stored.quoted_fee_kurus == 75_000

    types[0].fee_kurus = None
    await repo.update_service_type(types[0])
    await repo.delete_service_type(types[1])
    await repo.commit()
    assert await repo.list_service_types() == [types[2], types[0]]
    assert await repo.get_service_type(types[1].id) is None
    kept = await session.scalar(text("SELECT count(*) FROM service_types"))
    assert kept == 3  # removed from the list, not from the database


async def test_two_offices_at_once_cannot_split_a_skill_or_a_name(session: AsyncSession) -> None:
    """Each looks at what is there and then adds to it: without the write lock both
    would look before either had added."""
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    spellings = ("Kombi", "KOMBİ", "kombi", "KOMBI", "kombı")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        technicians = [
            client.post("/v1/technicians", json={"name": s, "max_jobs": 1, "skills": [s]})
            for s in spellings
        ]
        jobs = [client.post("/v1/jobs", json={"title": s, "skill": s}) for s in spellings]
        types = [
            client.post("/v1/service-types", json={"name": f"{s} bakımı", "skill": s})
            for s in spellings
        ]
        done = await asyncio.gather(*technicians, *jobs, *types)

    codes = [r.status_code for r in done]
    assert codes[:10] == [201] * 10
    assert sorted(codes[10:]) == [201, 409, 409, 409, 409]
    repo = PostgresRepository(session, actor="test")
    assert len(await repo.list_skills()) == 1


async def test_devices_are_listed_when_due_and_go_with_their_customer(
    session: AsyncSession,
) -> None:
    repo = PostgresRepository(session, actor="test")
    ayse = await repo.add_customer(Customer(name="Ayşe", phone="0532 000 00 01"))
    boiler = Device(ayse.id, "Baymak", "hvac", last_maintenance_on=date(2025, 12, 1))
    boiler.plan()
    other = Device(ayse.id, "Daikin", "hvac", serial_number="SN-2", next_due_on=date(2027, 6, 1))
    await repo.add_device(boiler)
    await repo.add_device(other)
    visit = Job(title="Service", skill="hvac", customer_id=ayse.id, maintenance=True)
    visit.use_device(boiler)
    await repo.add_job(visit)
    await repo.commit()

    stored = await repo.get_device(boiler.id)
    assert stored is not None and stored.next_due_on == date(2026, 12, 1)
    assert [(d.id, c.name) for d, c in await repo.list_due_devices(DAY, limit=10)] == [
        (boiler.id, "Ayşe")
    ]
    assert [j.id for j in await repo.list_unfinished_jobs_for_devices([boiler.id])] == [visit.id]
    assert await repo.list_unfinished_jobs_for_devices([]) == []
    assert {d.id for d in await repo.list_devices(customer_id=ayse.id)} == {boiler.id, other.id}
    reloaded = await repo.get_job(visit.id)
    assert reloaded is not None
    assert (reloaded.device_id, reloaded.device_label, reloaded.maintenance) == (
        boiler.id,
        "Baymak",
        True,
    )

    await repo.delete_customer(ayse)
    await repo.commit()

    assert await repo.list_devices() == []
    assert await repo.list_due_devices(DAY, limit=10) == []


async def _visit_with_fee(repo: PostgresRepository, fee_kurus: int) -> Job:
    """A finished visit, stored, with nothing collected for it yet."""
    tech = await repo.add_technician(Technician(name="Ada", max_jobs=5, skills=frozenset({"x"})))
    job = Job(title="Kombi", skill="x", customer_name="Zeynep")
    job.assign_to(tech.id, at(9))
    job.transition_to(JobStatus.COMPLETED)
    job.file_report(ServiceReport(work_done="Done", fee_kurus=fee_kurus))
    await repo.add_job(job)
    await repo.commit()
    return job


async def test_payments_are_stored_with_the_total_and_the_history(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="planner")
    job = await _visit_with_fee(repo, 1000)

    cash = Payment(job.id, 400, PaymentMethod.CASH, DAY, "planner")
    card = Payment(job.id, 600, PaymentMethod.CARD, DAY - timedelta(days=40), "planner", note="x")
    for payment in (cash, card):
        job.record_payment(payment.amount_kurus)
        await repo.add_payment(job, payment)
    await repo.commit()

    stored = await repo.get_job(job.id)
    assert stored is not None and (stored.paid_kurus, stored.balance_kurus) == (1000, 0)
    assert await repo.list_job_payments(job.id) == [cash, card]
    assert await repo.list_payments(DAY) == [cash]
    assert [j.id for j in await repo.get_jobs([job.id])] == [job.id]
    assert await repo.list_jobs(unpaid=True) == []

    job.remove_payment(card)
    await repo.delete_payment(job, card)
    await repo.commit()

    assert await repo.list_job_payments(job.id) == [cash]
    assert await repo.get_payment(card.id) is None
    assert [j.id for j in await repo.list_jobs(unpaid=True)] == [job.id]
    events = await repo.list_job_events(job.id)
    assert [(e.kind, e.note) for e in events[1:]] == [
        (JobEventKind.PAID, "cash 400"),
        (JobEventKind.PAID, "card 600"),
        (JobEventKind.PAYMENT_REMOVED, "card 600"),
    ]


async def test_the_database_refuses_more_money_than_the_fee(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    job = await _visit_with_fee(repo, 1000)

    row = await session.get(JobRow, job.id)
    assert row is not None
    row.paid_kurus = 1001
    with pytest.raises(IntegrityError, match="paid_within_fee"):
        await session.commit()


async def test_two_collections_at_once_take_the_money_once(session: AsyncSession) -> None:
    """The technician at the door and the planner at the desk record the same
    cash at the same moment. Without the row lock both would read "nothing paid
    yet" and both would succeed, leaving two payments for one fee."""
    repo = PostgresRepository(session, actor="test")
    job = await _visit_with_fee(repo, 1000)
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    body = {"amount_kurus": 1000, "method": "cash"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        responses = await asyncio.gather(
            client.post(f"/v1/jobs/{job.id}/payments", json=body),
            client.post(f"/v1/jobs/{job.id}/payments", json=body),
        )

    assert sorted(r.status_code for r in responses) == [201, 409]
    assert len(await PostgresRepository(session, actor="test").list_job_payments(job.id)) == 1


async def test_time_off_is_stored_and_what_is_over_is_left_out(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="test")
    today, tomorrow = day_bounds(local_day(datetime.now(UTC)))
    over = Leave(today - timedelta(days=3), today)
    this_morning = Leave(today, today + timedelta(hours=1))  # shown until the day is done
    next_week = Leave(tomorrow + timedelta(days=7), tomorrow + timedelta(days=9))
    ada = await repo.add_technician(
        Technician(
            name="Ada",
            max_jobs=4,
            skills=frozenset({"x"}),
            break_start=time(12),
            break_end=time(12, 45),
            days_off=frozenset({6, 7}),
        )
    )
    for leave in (next_week, over, this_morning):
        await repo.add_leave(ada, leave)
    await repo.commit()

    stored = await repo.get_technician(ada.id)
    assert stored is not None
    assert (stored.break_start, stored.break_end) == (time(12), time(12, 45))
    assert stored.days_off == frozenset({6, 7})
    assert stored.leaves == [this_morning, next_week]

    await repo.delete_leave(next_week)
    await repo.commit()
    [listed] = await repo.list_technicians()
    assert listed.leaves == [this_morning]
    # Nothing is gone for good: what was over and what was taken back are both still there.
    rows = {row.id: row.deleted_at for row in (await session.execute(select(LeaveRow))).scalars()}
    assert {id_: at_ is not None for id_, at_ in rows.items()} == {
        over.id: False,
        this_morning.id: False,
        next_week.id: True,
    }


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ("break_start = '12:00'", "break_is_inside_shift"),
        ("break_start = '07:00', break_end = '09:00'", "break_is_inside_shift"),
        ("days_off = '{0}'", "days_off_are_weekdays"),
    ],
)
async def test_the_database_refuses_impossible_hours(
    session: AsyncSession, change: str, constraint: str
) -> None:
    repo = PostgresRepository(session, actor="test")
    await repo.add_technician(Technician(name="Ada", max_jobs=1, skills=frozenset({"x"})))
    with pytest.raises(IntegrityError, match=constraint):
        await session.execute(text(f"UPDATE technicians SET {change}"))


async def test_leave_and_a_booking_at_once_cannot_both_win(session: AsyncSession) -> None:
    """One planner gives Ada the day off while another drops a job on it. Without the
    lock both would read a day that suits them, and she would be booked while away."""
    repo = PostgresRepository(session, actor="test")
    ada = await repo.add_technician(Technician(name="Ada", max_jobs=5, skills=frozenset({"x"})))
    jobs = [await repo.add_job(Job(title=f"J{i}", skill="x")) for i in range(4)]
    await repo.commit()
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    today = local_day(datetime.now(UTC))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        for n, job in enumerate(jobs, start=1):  # a new day each time: either may win the race
            opens, closes = day_bounds(today + timedelta(days=n))
            booking = {
                "technician_id": str(ada.id),
                "scheduled_start": (opens + timedelta(hours=9)).isoformat(),
            }
            leave = {"starts_at": opens.isoformat(), "ends_at": closes.isoformat()}
            on_leave, booked = await asyncio.gather(
                client.post(f"/v1/technicians/{ada.id}/leaves", json=leave),
                client.post(f"/v1/jobs/{job.id}/assign", json=booking),
            )
            assert sorted([on_leave.status_code // 100, booked.status_code // 100]) == [2, 4]
            loser = on_leave if on_leave.status_code == 409 else booked
            assert loser.json()["code"] in ("booked_during_leave", "on_leave")


async def _booked(repo: PostgresRepository, **fields: Any) -> Job:
    ada = await repo.add_technician(Technician(name="Ada", max_jobs=5, skills=frozenset({"x"})))
    job = await repo.add_job(Job(title="No heat", skill="x", **fields))
    ada.take(job, at(9), [])
    await repo.update_job(job)
    await repo.commit()
    return job


async def test_an_unfinished_visit_and_its_follow_up_are_stored(session: AsyncSession) -> None:
    repo = PostgresRepository(session, actor="ada@firma.test")
    visit = await _booked(repo, notes="Gate code 4512")

    follow_up = visit.leave_incomplete(VisitOutcome.AWAITING_PARTS, "Fan motor")
    await repo.update_job(visit)
    await repo.add_job(follow_up)
    await repo.commit()

    for job in (visit, follow_up):
        assert await repo.get_job(job.id) == job
    assert (visit.outcome, follow_up.follows_job_id) == (VisitOutcome.AWAITING_PARTS, visit.id)
    assert (await repo.list_job_events(visit.id))[-1].to_status is JobStatus.COMPLETED

    follow_up.awaiting_parts = False
    await repo.update_job(follow_up)
    await repo.commit()
    stored = await repo.get_job(follow_up.id)
    assert stored is not None and not stored.awaiting_parts
    assert (await repo.list_job_events(follow_up.id))[-1].kind is JobEventKind.EDITED


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ("outcome = 'customer_absent'", "outcome_of_a_completed_job"),  # it is still booked
        ("follows_job_id = id", "follows_job_and_outcome_together"),
        ("follows_outcome = 'return_visit'", "follows_job_and_outcome_together"),
    ],
)
async def test_the_database_refuses_half_a_follow_up(
    session: AsyncSession, change: str, constraint: str
) -> None:
    await _booked(PostgresRepository(session, actor="test"))
    with pytest.raises(IntegrityError, match=constraint):
        await session.execute(text(f"UPDATE jobs SET {change}"))


async def test_the_phone_and_the_office_at_once_open_one_follow_up(session: AsyncSession) -> None:
    """The technician says it on the phone while the planner, who heard it on a call,
    enters it too. Without the row lock both would find the visit still on, and the
    customer's work would wait in the queue twice."""
    visit = await _booked(PostgresRepository(session, actor="test"))
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[rate_limit] = lambda: None
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-API-Key": "test-key"}
    ) as client:
        responses = await asyncio.gather(
            *(
                client.post(f"/v1/jobs/{visit.id}/incomplete", json={"outcome": "return_visit"})
                for _ in range(3)
            )
        )

    assert sorted(r.status_code for r in responses) == [200, 409, 409]
    repo = PostgresRepository(session, actor="test")
    assert len(await repo.list_jobs(status=[JobStatus.PENDING])) == 1
