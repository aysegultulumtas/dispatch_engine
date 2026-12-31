import asyncio
from uuid import uuid4

import pytest
import redis
from fastapi.testclient import TestClient

from dispatch_engine.domain import (
    Assignment,
    DispatchRun,
    Job,
    RunReport,
    Unplaced,
    UnplacedReason,
)
from dispatch_engine.infra.memory import InMemoryRepository

from .conftest import FakeQueue


def test_create_dispatch_run_returns_202_and_enqueues(client: TestClient, queue: FakeQueue) -> None:
    r = client.post("/v1/dispatch-runs")
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "queued"
    assert body["assignments"] == []
    assert body["error"] is None
    assert len(queue.enqueued) == 1
    _func, run_id_arg = queue.enqueued[0]
    assert run_id_arg == body["id"]


def test_get_dispatch_run_returns_persisted_state(client: TestClient) -> None:
    created = client.post("/v1/dispatch-runs").json()
    r = client.get(f"/v1/dispatch-runs/{created['id']}")
    assert r.status_code == 200
    assert r.json() == created


def test_get_unknown_dispatch_run_returns_404(client: TestClient) -> None:
    assert client.get("/v1/dispatch-runs/00000000-0000-0000-0000-000000000000").status_code == 404


def test_list_dispatch_runs_newest_first(client: TestClient) -> None:
    first = client.post("/v1/dispatch-runs").json()
    second = client.post("/v1/dispatch-runs").json()
    listed = client.get("/v1/dispatch-runs?limit=5").json()
    assert [r["id"] for r in listed] == [second["id"], first["id"]]
    assert listed[0]["report"] is None and "created_at" in listed[0]
    assert client.get("/v1/dispatch-runs?limit=500").status_code == 422


def test_an_unreachable_queue_says_so_and_leaves_no_run_waiting(
    client: TestClient, queue: FakeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_: object, **__: object) -> None:
        raise redis.ConnectionError("no route to redis")

    monkeypatch.setattr(queue, "enqueue", down)
    headers = {"Idempotency-Key": "optimize-1"}
    r = client.post("/v1/dispatch-runs", headers=headers)
    assert r.status_code == 503
    assert "try again" in r.json()["detail"]
    [run] = client.get("/v1/dispatch-runs").json()
    assert (run["status"], run["error"]) == ("failed", "queue unavailable")  # not stuck queued

    monkeypatch.undo()
    assert client.post("/v1/dispatch-runs", headers=headers).status_code == 202  # same key


def test_a_run_names_the_jobs_it_mentions_and_no_others(
    client: TestClient, repo: InMemoryRepository
) -> None:
    """The runs page used to download every job there is to put titles on a few."""
    booked, before, waiting, blocker, other, removed = (
        Job(title, "hvac")
        for title in ("Booked", "Before", "Waiting", "Blocker", "Other", "Removed")
    )
    run = DispatchRun()
    run.start()
    unplaced = Unplaced(waiting.id, UnplacedReason.FULLY_BOOKED, "booked up", (blocker.id,))
    report = RunReport(2, 10, 1.0, 1, 10, 1.0, [unplaced])
    run.succeed(
        [
            Assignment(booked.id, uuid4(), previous_job_id=before.id),
            Assignment(removed.id, uuid4()),
        ],
        report,
    )

    async def store() -> None:
        for job in (booked, before, waiting, blocker, other, removed):
            await repo.add_job(job)
        await repo.delete_job(removed)
        await repo.add_dispatch_run(run)

    asyncio.run(store())

    jobs = client.get(f"/v1/dispatch-runs/{run.id}/jobs").json()
    assert {j["title"] for j in jobs} == {"Booked", "Before", "Waiting", "Blocker"}
    assert set(jobs[0]) == {"id", "title", "window_start", "window_end"}
    assert client.get(f"/v1/dispatch-runs/{uuid4()}/jobs").status_code == 404
