"""Integration test for the RQ task against a real Postgres + Redis (docker
compose up -d postgres redis). Skipped automatically if either is unreachable
— except in CI (CI=true), where that's a broken pipeline, not a reason to
report green (same policy as test_postgres_repository.py).

run_dispatch() does its own asyncio.run() internally (it's written to be
called from a sync RQ worker process), so this test cannot itself be an
`async def` — asyncio.run() cannot start inside an already-running event
loop. Everything async here is a standalone coroutine run via its own
asyncio.run() call instead of an async test + fixture."""

import asyncio
import os
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.domain import (
    DispatchEngine,
    DispatchRun,
    DispatchRunStatus,
    Job,
    JobStatus,
    Leave,
    Technician,
    UnplacedReason,
    day_bounds,
    local_day,
)
from dispatch_engine.infra.db import Base
from dispatch_engine.infra.postgres import PostgresRepository
from dispatch_engine.infra.queue import REDIS_URL
from dispatch_engine.worker.tasks import run_dispatch

from .conftest import jobs_read

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch_test"
)
IN_CI = bool(os.environ.get("CI"))


def _unreachable(reason: str) -> None:
    if IN_CI:
        pytest.fail(f"Postgres/Redis required in CI but unreachable: {reason}")
    pytest.skip(f"Postgres/Redis not reachable: {reason}")


async def _seed() -> tuple[UUID, UUID, UUID]:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except OSError as exc:
        await engine.dispose()
        _unreachable(str(exc))
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as s:
        repo = PostgresRepository(s, actor="test")
        tech = await repo.add_technician(
            Technician(name="Ada", max_jobs=1, skills=frozenset({"hvac"}))
        )
        job = await repo.add_job(Job(title="Fix AC", skill="hvac"))
        run = await repo.add_dispatch_run(DispatchRun())
        await repo.commit()
    await engine.dispose()
    return tech.id, job.id, run.id


async def _assert_and_drop(job_id: UUID, tech_id: UUID, run_id: UUID) -> None:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as s:
        repo = PostgresRepository(s, actor="test")
        run = await repo.get_dispatch_run(run_id)
        assert run is not None
        assert run.status is DispatchRunStatus.SUCCEEDED
        assert [(a.job_id, a.technician_id) for a in run.assignments] == [(job_id, tech_id)]
        job = await repo.get_job(job_id)
        assert job is not None
        assert job.status is JobStatus.ASSIGNED
        assert job.scheduled_start is not None
        assert run.assignments[0].scheduled_start == job.scheduled_start
        assert run.report is not None
        assert (run.report.considered, run.report.unplaced) == (1, [])
        events = await repo.list_job_events(job_id)
        assert [(e.from_status, e.to_status, e.actor) for e in events][1:] == [
            (JobStatus.PENDING, JobStatus.ASSIGNED, f"worker:{run_id}")
        ]  # after the job's creation
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def test_worker_runs_dispatch_run_and_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.RedisError as exc:
        _unreachable(str(exc))

    # The task reads DATABASE_URL from its own module (bound at import time),
    # not the environment directly — point it at the disposable test DB,
    # never the dev one (see docker/init-test-db.sql and Faz 4's history).
    monkeypatch.setattr("dispatch_engine.worker.tasks.DATABASE_URL", TEST_DATABASE_URL)

    tech_id, job_id, run_id = asyncio.run(_seed())

    run_dispatch(str(run_id))
    run_dispatch(str(run_id))  # idempotency: no-op, must not double-assign or error

    asyncio.run(_assert_and_drop(job_id, tech_id, run_id))


async def _status(run_id: UUID, *, drop: bool = False) -> tuple[DispatchRunStatus, str | None]:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        run = await PostgresRepository(s, actor="test").get_dispatch_run(run_id)
        assert run is not None
        result = (run.status, run.error)
    if drop:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()
    return result


def _flaky_solver(monkeypatch: pytest.MonkeyPatch, failures: int) -> None:
    """The planner raises a connection-style error `failures` times, then works."""
    real = DispatchEngine.dispatch_all
    calls = {"n": 0}

    def flaky(self: DispatchEngine, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] <= failures:
            raise ConnectionError("database went away")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(DispatchEngine, "dispatch_all", flaky)


def test_a_transient_failure_is_retried_and_the_run_still_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.RedisError as exc:
        _unreachable(str(exc))
    monkeypatch.setattr("dispatch_engine.worker.tasks.DATABASE_URL", TEST_DATABASE_URL)
    tech_id, job_id, run_id = asyncio.run(_seed())

    _flaky_solver(monkeypatch, failures=1)
    rq_job = SimpleNamespace(retries_left=2)  # what RQ holds during the first attempt
    monkeypatch.setattr("dispatch_engine.worker.tasks.get_current_job", lambda: rq_job)

    with pytest.raises(ConnectionError):
        run_dispatch(str(run_id))
    # Not final: RQ will run it again, so the run must not be closed as failed.
    assert asyncio.run(_status(run_id))[0] is DispatchRunStatus.RUNNING

    rq_job.retries_left = 1  # RQ decrements it when it schedules the retry
    run_dispatch(str(run_id))
    asyncio.run(_assert_and_drop(job_id, tech_id, run_id))


def test_the_last_attempt_that_fails_closes_the_run_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.RedisError as exc:
        _unreachable(str(exc))
    monkeypatch.setattr("dispatch_engine.worker.tasks.DATABASE_URL", TEST_DATABASE_URL)
    _, _, run_id = asyncio.run(_seed())

    _flaky_solver(monkeypatch, failures=1)
    monkeypatch.setattr(
        "dispatch_engine.worker.tasks.get_current_job", lambda: SimpleNamespace(retries_left=0)
    )
    with pytest.raises(ConnectionError):
        run_dispatch(str(run_id))
    status, error = asyncio.run(_status(run_id, drop=True))
    assert status is DispatchRunStatus.FAILED
    assert error == "database went away"


async def _add_history(tech_id: UUID) -> set[UUID]:
    """Visits this technician finished long ago."""
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        repo = PostgresRepository(s, actor="test")
        done = [
            Job(
                title="Fixed AC",
                skill="hvac",
                status=JobStatus.COMPLETED,
                technician_id=tech_id,
                scheduled_start=datetime.now(UTC) - timedelta(days=days),
            )
            for days in range(30, 35)
        ]
        for job in done:
            await repo.add_job(job)
        await repo.commit()
    await engine.dispose()
    return {job.id for job in done}


def test_a_run_reads_only_what_waits_and_what_is_booked(monkeypatch: pytest.MonkeyPatch) -> None:
    """It used to load every job ever done to pick out the waiting ones."""
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.RedisError as exc:
        _unreachable(str(exc))
    monkeypatch.setattr("dispatch_engine.worker.tasks.DATABASE_URL", TEST_DATABASE_URL)
    tech_id, job_id, run_id = asyncio.run(_seed())
    history = asyncio.run(_add_history(tech_id))

    with jobs_read() as seen:
        run_dispatch(str(run_id))

    asyncio.run(_assert_and_drop(job_id, tech_id, run_id))
    assert job_id in seen
    assert not seen & history


async def _two_weeks_off(tech_id: UUID) -> None:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        repo = PostgresRepository(s, actor="test")
        ada = await repo.get_technician(tech_id, for_update=True)
        assert ada is not None
        today, _ = day_bounds(local_day(datetime.now(UTC)))
        leave = Leave(today, today + timedelta(days=14))
        ada.go_on_leave(leave, [])
        await repo.add_leave(ada, leave)
        await repo.commit()
    await engine.dispose()


async def _left_waiting(run_id: UUID, job_id: UUID) -> tuple[JobStatus, UnplacedReason, str]:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        repo = PostgresRepository(s, actor="test")
        run, job = await repo.get_dispatch_run(run_id), await repo.get_job(job_id)
        assert run is not None and run.report is not None and job is not None
        assert (run.status, run.assignments) == (DispatchRunStatus.SUCCEEDED, [])
        [left] = run.report.unplaced
        assert left.job_id == job_id
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()
    return job.status, left.reason, left.detail


def test_leave_given_while_a_run_is_planning_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan is made on a snapshot, which takes a while; what changed meanwhile is
    looked at again before anything is saved."""
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.RedisError as exc:
        _unreachable(str(exc))
    monkeypatch.setattr("dispatch_engine.worker.tasks.DATABASE_URL", TEST_DATABASE_URL)
    tech_id, job_id, run_id = asyncio.run(_seed())
    real = DispatchEngine.dispatch_all

    def overtaken(self: DispatchEngine, *args: Any, **kwargs: Any) -> Any:
        plan = real(self, *args, **kwargs)
        assert len(plan.assignments) == 1
        office = threading.Thread(target=lambda: asyncio.run(_two_weeks_off(tech_id)))
        office.start()
        office.join()
        return plan

    monkeypatch.setattr(DispatchEngine, "dispatch_all", overtaken)
    run_dispatch(str(run_id))

    status, reason, detail = asyncio.run(_left_waiting(run_id, job_id))
    assert (status, reason) == (JobStatus.PENDING, UnplacedReason.CHANGED_DURING_RUN)
    assert "Ada is on leave" in detail


async def _part_is_missing(job_id: UUID) -> None:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        repo = PostgresRepository(s, actor="test")
        job = await repo.get_job(job_id, for_update=True)
        assert job is not None
        job.awaiting_parts = True
        await repo.update_job(job)
        await repo.commit()
    await engine.dispose()


def test_a_part_found_missing_while_a_run_is_planning_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.RedisError as exc:
        _unreachable(str(exc))
    monkeypatch.setattr("dispatch_engine.worker.tasks.DATABASE_URL", TEST_DATABASE_URL)
    _, job_id, run_id = asyncio.run(_seed())
    real = DispatchEngine.dispatch_all

    def overtaken(self: DispatchEngine, *args: Any, **kwargs: Any) -> Any:
        plan = real(self, *args, **kwargs)
        assert len(plan.assignments) == 1
        office = threading.Thread(target=lambda: asyncio.run(_part_is_missing(job_id)))
        office.start()
        office.join()
        return plan

    monkeypatch.setattr(DispatchEngine, "dispatch_all", overtaken)
    run_dispatch(str(run_id))

    status, reason, detail = asyncio.run(_left_waiting(run_id, job_id))
    assert (status, reason) == (JobStatus.PENDING, UnplacedReason.CHANGED_DURING_RUN)
    assert "waiting for a part" in detail
