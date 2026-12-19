"""Closing a screen must not break the database pool.

A browser that reloads or closes a tab cancels its live-feed request, often in
the middle of a query. That used to hand a half-closed connection back to the
pool, so the next requests (anyone's) answered 500 "connection is closed".

Needs the disposable dispatch_test database (docker compose up -d postgres),
same skip/CI policy as test_postgres_repository.py."""

import contextlib
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import anyio
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from dispatch_engine.api import deps
from dispatch_engine.api.routes import dispatch_runs, events
from dispatch_engine.api.security import Principal
from dispatch_engine.domain import DispatchRun
from dispatch_engine.infra.accounts import Role
from dispatch_engine.infra.db import Base
from dispatch_engine.infra.postgres import PostgresRepository

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch_test"
)
IN_CI = bool(os.environ.get("CI"))


@pytest.fixture
async def one_connection() -> AsyncIterator[AsyncEngine]:
    """A pool of exactly one, so a broken connection cannot hide behind a good one."""
    engine = create_async_engine(TEST_DATABASE_URL, pool_size=1, max_overflow=0)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except OSError as exc:
        await engine.dispose()
        if IN_CI:
            pytest.fail(f"Postgres required in CI but unreachable: {exc}")
        pytest.skip(f"Postgres not reachable: {exc}")
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


class _StaysConnected:
    async def is_disconnected(self) -> bool:
        return False


async def _allowed() -> bool:
    return True


async def _watch_the_feed(run: DispatchRun) -> None:
    """One screen's live feed, with the session the API would give it."""
    async with contextlib.asynccontextmanager(deps.get_db_session)() as session:
        repo = PostgresRepository(session, actor="test")
        dispatcher = Principal(role=Role.ADMIN, account=None, rate_key="key:test")
        async for _ in events._changes(_StaysConnected(), repo, dispatcher, 0, _allowed):  # type: ignore[arg-type]
            pass


async def _watch_a_run(run: DispatchRun) -> None:
    """The Runs page following a batch run that has not finished."""
    async with contextlib.asynccontextmanager(deps.get_db_session)() as session:
        repo = PostgresRepository(session, actor="test")
        async for _ in dispatch_runs._events(repo, run):
            pass


@pytest.mark.parametrize("screen_open", [_watch_the_feed, _watch_a_run])
async def test_a_closed_screen_leaves_the_pool_usable(
    one_connection: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    screen_open: Callable[[DispatchRun], Coroutine[Any, Any, None]],
) -> None:
    maker = async_sessionmaker(one_connection, expire_on_commit=False)
    monkeypatch.setattr(deps, "async_session_maker", maker)
    monkeypatch.setattr(events, "POLL_INTERVAL", 0)  # always mid-query
    monkeypatch.setattr(dispatch_runs, "EVENT_POLL_INTERVAL", 0)
    # Stored outside the cancelled task: the route loads it before the stream starts.
    async with maker() as session:
        repo = PostgresRepository(session, actor="test")
        run = await repo.add_dispatch_run(DispatchRun())
        await repo.commit()

    for attempt in range(40):
        async with anyio.create_task_group() as screen:
            screen.start_soon(screen_open, run)
            await anyio.sleep(0.005 + attempt * 0.0007)
            screen.cancel_scope.cancel()  # the browser went away
        async with maker() as session:
            assert (await session.execute(text("select 1"))).scalar_one() == 1, attempt
