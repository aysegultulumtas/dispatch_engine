import contextlib
import os
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

from dispatch_engine.api.app import create_app
from dispatch_engine.api.deps import get_queue, get_repository
from dispatch_engine.api.ratelimit import login_rate_limit, rate_limit
from dispatch_engine.infra.accounts import InMemoryAccountStore
from dispatch_engine.infra.idempotency import InMemoryIdempotencyStore
from dispatch_engine.infra.memory import InMemoryRepository
from dispatch_engine.infra.orm import JobRow

TEST_API_KEY = "test-key"


@pytest.fixture(autouse=True, scope="session")
def api_key_env() -> Iterator[None]:
    # create_app() refuses to start without API_KEY (no default on purpose).
    previous = os.environ.get("API_KEY")
    os.environ["API_KEY"] = TEST_API_KEY
    yield
    if previous is None:
        del os.environ["API_KEY"]
    else:
        os.environ["API_KEY"] = previous


class FakeQueue:
    """Records enqueue() calls instead of talking to Redis/RQ. API tests only need
    to know a run was queued, not that a worker actually picked it up — that's
    covered by tests/test_worker.py against a real Redis+Postgres."""

    def __init__(self) -> None:
        self.enqueued: list[tuple[Any, ...]] = []

    def enqueue(self, func: Any, *args: Any, **kwargs: Any) -> None:
        self.enqueued.append((func, *args))


@pytest.fixture
def queue() -> FakeQueue:
    return FakeQueue()


@pytest.fixture
def idempotency_store() -> InMemoryIdempotencyStore:
    return InMemoryIdempotencyStore()


@pytest.fixture
def repo(accounts: InMemoryAccountStore) -> InMemoryRepository:
    return InMemoryRepository(accounts=accounts)


@pytest.fixture
def accounts() -> InMemoryAccountStore:
    return InMemoryAccountStore()


@pytest.fixture
def app(
    queue: FakeQueue,
    idempotency_store: InMemoryIdempotencyStore,
    repo: InMemoryRepository,
    accounts: InMemoryAccountStore,
) -> FastAPI:
    # Fresh app + in-memory repository per test: no Postgres needed for API tests,
    # keeps CI fast (Postgres-backed behavior is covered by test_postgres_repository.py).
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_queue] = lambda: queue
    app.dependency_overrides[rate_limit] = lambda: None  # real Redis: tests/test_ratelimit.py
    app.dependency_overrides[login_rate_limit] = lambda: None
    app.state.idempotency_store = idempotency_store
    app.state.account_store = accounts
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # https: the session cookie is Secure, and a client must not send it over http.
    with TestClient(app, base_url="https://testserver") as c:
        c.headers["X-API-Key"] = TEST_API_KEY  # every test is authenticated unless it opts out
        yield c


@contextlib.contextmanager
def jobs_read() -> Iterator[set[UUID]]:
    """The id of every job row the code inside takes out of the database."""
    seen: set[UUID] = set()

    def note(row: JobRow, *_: Any) -> None:
        seen.add(row.id)

    for name in ("load", "refresh"):
        event.listen(JobRow, name, note)
    try:
        yield seen
    finally:
        for name in ("load", "refresh"):
            event.remove(JobRow, name, note)
