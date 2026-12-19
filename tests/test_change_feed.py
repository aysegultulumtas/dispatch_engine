"""GET /v1/events/stream: the live change feed."""

import asyncio
import json
import threading
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.api.routes import events
from dispatch_engine.api.security import Principal
from dispatch_engine.domain import OPERATING_TZ, Job, JobStatus, Technician
from dispatch_engine.infra.accounts import Account, InMemoryAccountStore, Role, hash_password
from dispatch_engine.infra.memory import InMemoryRepository

NINE = datetime.combine(date(2030, 1, 7), time(9), OPERATING_TZ)


class _Connected:
    async def is_disconnected(self) -> bool:
        return False


@pytest.fixture(autouse=True)
def fast_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(events, "STREAM_LIFETIME", timedelta(seconds=0.3))


def _frames(raw: str) -> list[dict[str, Any]]:
    frames = []
    for block in raw.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if fields.get("event") == "job":
            frames.append({**json.loads(fields["data"]), "frame_id": int(fields["id"])})
    return frames


async def _allowed() -> bool:
    return True


async def _drain(repo: InMemoryRepository, principal: Principal, cursor: int) -> str:
    return "".join(
        [chunk async for chunk in events._changes(_Connected(), repo, principal, cursor, _allowed)]  # type: ignore[arg-type]
    )


def _staff() -> Principal:
    return Principal(role=Role.DISPATCHER, account=None, rate_key="t")


def _technician(tech: Technician) -> Principal:
    account = Account(email="t@example.com", name="t", role=Role.TECHNICIAN, technician_id=tech.id)
    return Principal(role=Role.TECHNICIAN, account=account, rate_key="t")


async def _world() -> tuple[InMemoryRepository, Technician, Technician, Job, Job]:
    repo = InMemoryRepository()
    ada = await repo.add_technician(Technician("Ada", 5, frozenset({"x"})))
    bob = await repo.add_technician(Technician("Bob", 5, frozenset({"x"})))
    mine = await repo.add_job(Job("Ada's", "x"))  # seq 1: created
    theirs = await repo.add_job(Job("Bob's", "x"))  # seq 2: created
    ada.take(mine, NINE, [])
    await repo.update_job(mine)  # seq 3
    bob.take(theirs, NINE, [])
    await repo.update_job(theirs)  # seq 4
    return repo, ada, bob, mine, theirs


def test_resumes_after_the_last_event_the_client_saw() -> None:
    async def scenario() -> list[dict[str, Any]]:
        repo, *_ = await _world()
        return _frames(await _drain(repo, _staff(), cursor=3))

    frames = asyncio.run(scenario())
    assert [(f["frame_id"], f["seq"], f["to_status"]) for f in frames] == [(4, 4, "assigned")]


def test_staff_hear_about_new_jobs() -> None:
    async def scenario() -> list[dict[str, Any]]:
        repo, *_ = await _world()
        await repo.add_job(Job("Walk-in", "x"))  # seq 5
        return _frames(await _drain(repo, _staff(), cursor=4))

    frames = asyncio.run(scenario())
    assert [(f["seq"], f["kind"], f["to_status"]) for f in frames] == [(5, "created", "pending")]


def test_technician_sees_their_jobs_including_one_taken_away() -> None:
    async def scenario() -> list[dict[str, Any]]:
        repo, ada, bob, mine, theirs = await _world()
        bob.take(mine, NINE + timedelta(hours=3), [theirs])  # moved from Ada to Bob: seq 5
        await repo.update_job(mine)
        theirs.transition_to(JobStatus.EN_ROUTE)  # Bob's own business: seq 6
        await repo.update_job(theirs)
        return _frames(await _drain(repo, _technician(ada), cursor=0))

    frames = asyncio.run(scenario())
    # Not the creations either: an unassigned job is nobody's yet.
    assert [(f["seq"], f["kind"]) for f in frames] == [(3, "status_changed"), (5, "rescheduled")]
    assert frames[-1]["from_technician_id"] != frames[-1]["technician_id"]


def test_endpoint_streams_new_changes_with_ids(
    client: TestClient, repo: InMemoryRepository
) -> None:
    tech = client.post("/v1/technicians", json={"name": "Ada", "max_jobs": 3, "skills": ["hvac"]})
    job = client.post("/v1/jobs", json={"title": "AC", "skill": "hvac"}).json()
    start = datetime.now(UTC).astimezone(OPERATING_TZ).date() + timedelta(days=1)
    client.post(
        f"/v1/jobs/{job['id']}/assign",
        json={
            "technician_id": tech.json()["id"],
            "scheduled_start": datetime.combine(start, time(9), OPERATING_TZ).isoformat(),
        },
    )  # seq 1 (created) and 2, before the stream opens: a fresh screen does not replay them

    with client.stream("GET", "/v1/events/stream") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"] == "no-cache"
        body = "".join(r.iter_text())
    assert body.startswith("retry: 3000")
    assert _frames(body) == []

    with client.stream("GET", "/v1/events/stream", headers={"Last-Event-ID": "0"}) as r:
        replay = _frames("".join(r.iter_text()))
    assert [(f["frame_id"], f["job_id"], f["kind"]) for f in replay] == [
        (1, job["id"], "created"),
        (2, job["id"], "status_changed"),
    ]


def test_a_quiet_stream_sends_visible_pings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events, "HEARTBEAT_INTERVAL", 0.05)

    async def scenario() -> str:
        repo, *_ = await _world()
        return await _drain(repo, _staff(), cursor=4)  # nothing new after seq 4

    raw = asyncio.run(scenario())
    assert "event: ping\ndata: {}" in raw  # a named event, so page script can see it
    assert _frames(raw) == []


def test_after_resumes_a_new_stream(client: TestClient, repo: InMemoryRepository) -> None:
    async def seed() -> None:
        ada = await repo.add_technician(Technician("Ada", 5, frozenset({"x"})))
        for title in ("a", "b"):
            job = await repo.add_job(Job(title, "x"))
            ada.take(job, NINE + timedelta(hours=len(title) * 2 + (title == "b")), [])
            await repo.update_job(job)

    asyncio.run(seed())
    with client.stream("GET", "/v1/events/stream?after=3") as r:  # a: 1, 2; b: 3, 4
        frames = _frames("".join(r.iter_text()))
    assert [f["frame_id"] for f in frames] == [4]


def test_a_feed_sends_nothing_once_its_session_has_ended(
    app: FastAPI,
    client: TestClient,
    accounts: InMemoryAccountStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(events, "STREAM_LIFETIME", timedelta(seconds=1.5))
    password = "correct horse battery"
    account = Account(email="d@example.com", name="D", role=Role.DISPATCHER)
    asyncio.run(accounts.add(account, hash_password(password)))

    def sign_out_then_change_something() -> None:
        accounts._sessions.clear()  # what sign-out, expiry and a demo reset all do
        client.post("/v1/jobs", json={"title": "after sign-out", "skill": "hvac"})

    with TestClient(app, base_url="https://testserver") as browser:
        login = {"email": "d@example.com", "password": password}
        assert browser.post("/v1/auth/login", json=login).status_code == 200
        threading.Timer(0.3, sign_out_then_change_something).start()
        stream = browser.get("/v1/events/stream")
    assert stream.status_code == 200
    assert _frames(stream.text) == []
