"""Resetting the demo: only on a demo database, and once a day after 04:00.

The database parts run against the disposable dispatch_test database (docker
compose up -d postgres), same skip/CI policy as test_postgres_repository.py.
"""

import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.api.app import create_app
from dispatch_engine.api.deps import get_db_session
from dispatch_engine.api.ratelimit import rate_limit
from dispatch_engine.demo import __main__ as demo_cli
from dispatch_engine.demo.seed import demo_loaded_at, demo_service_types, reset_demo
from dispatch_engine.domain import OPERATING_TZ, Leave, ServiceType, day_bounds
from dispatch_engine.infra.db import Base
from dispatch_engine.infra.orm import AccountRow, CompanyRow, ServiceTypeRow
from dispatch_engine.infra.postgres import PostgresRepository
from dispatch_engine.worker.demo_reset import reset_due, reset_if_due

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch_test"
)
IN_CI = bool(os.environ.get("CI"))


def local(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=OPERATING_TZ)


@pytest.mark.parametrize(
    ("loaded_at", "now", "due"),
    [
        (local(6, 14), local(7, 3, 59), False),  # loaded after yesterday's 13:00
        (local(6, 14), local(7, 4), True),  # 04:00: today's day
        (local(7, 4, 5), local(7, 12, 59), False),  # still the morning's day
        (local(7, 4, 5), local(7, 13), True),  # 13:00: tomorrow's day, not a half-gone today
        (local(7, 13, 5), local(7, 23), False),  # already reset this afternoon
        (local(5, 14), local(7, 2), True),  # worker was down at yesterday's resets
        (local(7, 13, 5).astimezone(UTC), local(8, 1).astimezone(UTC), False),  # any zone
    ],
)
def test_reset_is_due_once_after_each_reset_time(
    loaded_at: datetime, now: datetime, due: bool
) -> None:
    assert reset_due(now, loaded_at) is due


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    test_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except OSError as exc:
        await test_engine.dispose()
        if IN_CI:
            pytest.fail(f"Postgres required in CI but unreachable: {exc}")
        pytest.skip(f"Postgres not reachable: {exc}")

    async with async_sessionmaker(test_engine, expire_on_commit=False)() as s:
        yield s

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await test_engine.dispose()


async def test_reset_endpoint_refuses_a_database_that_is_not_a_demo(session: AsyncSession) -> None:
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
        refused = await client.post("/v1/admin/demo/reset")
        assert refused.status_code == 409

        await reset_demo(session, datetime.now(OPERATING_TZ).date())
        first = await demo_loaded_at(session)
        visitors = ServiceType("Anything a visitor typed", "hvac")
        repo = PostgresRepository(session, actor="test")
        await repo.add_service_type(visitors)
        someone = (await repo.list_technicians())[0]
        midnight, _ = day_bounds(datetime.now(OPERATING_TZ).date() + timedelta(days=3))
        await repo.add_leave(someone, Leave(midnight, midnight + timedelta(days=1)))
        await session.commit()  # end the read so the next load time is a new transaction's

        done = await client.post("/v1/admin/demo/reset")
        assert done.status_code == 200
        assert (done.json()["technicians"], done.json()["jobs"]) == (8, 40)

    reloaded = await demo_loaded_at(session)
    assert first is not None and reloaded is not None and reloaded > first
    repo = PostgresRepository(session, actor="test")
    assert len(await repo.list_technicians()) == 8
    offered = {s.name for s in await repo.list_service_types()}
    assert offered == {s.name for s in demo_service_types()}  # the visitor's is gone
    # One load's worth of past visits, not two: the reset wiped the payments too.
    assert len(await repo.list_payments(date(2000, 1, 1))) == 4
    assert len(await repo.list_jobs(unpaid=True)) == 3
    [held] = [job for job in await repo.list_jobs() if job.awaiting_parts]
    assert held.follows_job_id in {j.id for j in await repo.list_jobs() if j.outcome}


async def test_command_line_reset_refuses_real_data(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dispatch_engine.demo.__main__.DATABASE_URL", TEST_DATABASE_URL)
    day = datetime.now(OPERATING_TZ).date()
    # A fresh pilot: nothing but the operator's own account.
    admin = AccountRow(email="op@firm.test", name="Op", password_hash="x", role="admin")
    session.add(admin)
    await session.commit()

    with pytest.raises(SystemExit, match="refusing to wipe"):
        await demo_cli._reset(day)
    assert await demo_loaded_at(session) is None
    assert await session.scalar(select(AccountRow.email)) == "op@firm.test"

    await session.delete(admin)
    # Typed in before anything else.
    for first in (
        CompanyRow(id=1, name="Firma Isı"),
        ServiceTypeRow(name="Kombi bakımı", skill="kombi", duration_min=45),
    ):
        session.add(first)
        await session.commit()
        with pytest.raises(SystemExit, match="refusing to wipe"):
            await demo_cli._reset(day)
        await session.delete(first)
        await session.commit()
    await demo_cli._reset(day)  # an empty database is fair game
    await session.commit()
    await demo_cli._reset(day)  # and so is one that already is the demo


async def test_anyone_may_ask_whether_this_is_the_demo(session: AsyncSession) -> None:
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def db_session() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = db_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anonymous:
        assert (await anonymous.get("/v1/auth/demo")).json() == {"demo": False}
        await reset_demo(session, datetime.now(OPERATING_TZ).date())
        await session.commit()
        assert (await anonymous.get("/v1/auth/demo")).json() == {"demo": True}


async def test_daily_reset_leaves_other_databases_alone(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dispatch_engine.worker.tasks.DATABASE_URL", TEST_DATABASE_URL)
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    assert await reset_if_due(tomorrow) is False  # no demo here: never wiped

    await reset_demo(session, datetime.now(OPERATING_TZ).date())
    await session.commit()
    assert await reset_if_due(tomorrow) is True
    assert await reset_if_due(datetime.now(UTC)) is False  # just loaded: not due again
