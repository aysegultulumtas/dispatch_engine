"""Editing and removing technicians and jobs. A change that would break work
already booked is refused; a removal hides the row and keeps its history."""

import asyncio
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.infra.accounts import Account, InMemoryAccountStore, Role, hash_password

ADA = {"name": "Ada", "max_jobs": 3, "skills": ["hvac", "plumbing"]}
NINE = "2030-01-07T09:00:00+03:00"
ELEVEN = "2030-01-07T11:00:00+03:00"


def _technician(client: TestClient, **changes: Any) -> dict[str, Any]:
    return dict(client.post("/v1/technicians", json={**ADA, **changes}).json())


def _job(client: TestClient, **changes: Any) -> dict[str, Any]:
    body = {"title": "Boiler service", "skill": "hvac", **changes}
    return dict(client.post("/v1/jobs", json=body).json())


def _booked(client: TestClient, start: str = NINE, **changes: Any) -> tuple[str, str]:
    """A technician holding one job at `start`."""
    technician = _technician(client)
    job = _job(client, **changes)
    r = client.post(
        f"/v1/jobs/{job['id']}/assign",
        json={"technician_id": technician["id"], "scheduled_start": start},
    )
    assert r.status_code == 200, r.text
    return technician["id"], job["id"]


def _kinds(client: TestClient, job_id: str) -> list[str]:
    return [e["kind"] for e in client.get(f"/v1/jobs/{job_id}/events").json()]


def test_a_technician_can_be_edited(client: TestClient) -> None:
    technician = _technician(client)
    body = {**ADA, "name": "Ada L.", "skills": ["electrical"], "shift_start": "09:00"}
    r = client.put(f"/v1/technicians/{technician['id']}", json=body)
    assert r.status_code == 200
    assert (r.json()["name"], r.json()["skills"], r.json()["shift_start"]) == (
        "Ada L.",
        ["electrical"],
        "09:00:00",
    )
    assert client.get("/v1/technicians").json() == [r.json()]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"skills": ["plumbing"]}, "skill_mismatch"),
        ({"active": False}, "has_booked_work"),
        ({"shift_start": "10:00"}, "schedule_conflict"),
        ({"shift_end": "09:30"}, "schedule_conflict"),
    ],
)
def test_a_technician_edit_that_breaks_booked_work_is_refused(
    client: TestClient, changes: dict[str, Any], code: str
) -> None:
    technician_id, _ = _booked(client)
    r = client.put(f"/v1/technicians/{technician_id}", json={**ADA, **changes})
    assert (r.status_code, r.json()["code"]) == (409, code)
    assert client.get("/v1/technicians").json()[0]["skills"] == ["hvac", "plumbing"]


def test_the_job_limit_cannot_drop_below_what_is_booked(client: TestClient) -> None:
    technician_id, _ = _booked(client)
    second = _job(client)
    client.post(
        f"/v1/jobs/{second['id']}/assign",
        json={"technician_id": technician_id, "scheduled_start": ELEVEN},
    )
    r = client.put(f"/v1/technicians/{technician_id}", json={**ADA, "max_jobs": 1})
    assert (r.status_code, r.json()["code"]) == (409, "capacity_exceeded")


def test_removing_a_technician_waits_for_their_booked_work(
    app: FastAPI, client: TestClient, accounts: InMemoryAccountStore
) -> None:
    technician_id, job_id = _booked(client)
    password = "correct horse battery"
    account = Account(
        email="ada@example.com",
        name="Ada",
        role=Role.TECHNICIAN,
        technician_id=UUID(technician_id),
    )
    asyncio.run(accounts.add(account, hash_password(password)))
    url = f"/v1/technicians/{technician_id}"

    r = client.delete(url)
    assert (r.status_code, r.json()["code"]) == (409, "has_booked_work")

    assert client.post(f"/v1/jobs/{job_id}/unassign").status_code == 200
    with TestClient(app, base_url="https://testserver") as ada:
        login = {"email": "ada@example.com", "password": password}
        assert ada.post("/v1/auth/login", json=login).status_code == 200
        assert client.delete(url).status_code == 204
        assert ada.get("/v1/me/jobs").status_code == 401  # signed out with the record
        assert ada.post("/v1/auth/login", json=login).status_code == 401

    assert client.get("/v1/technicians").json() == []
    assert client.delete(url).status_code == 404
    assert client.put(url, json=ADA).status_code == 404


def test_a_waiting_job_can_be_edited_and_the_change_is_audited(client: TestClient) -> None:
    job = _job(client)
    body = {"title": "Boiler repair", "skill": "plumbing", "priority": "urgent"}
    r = client.put(f"/v1/jobs/{job['id']}", json=body)
    assert r.status_code == 200
    assert (r.json()["title"], r.json()["priority"], r.json()["status"]) == (
        "Boiler repair",
        "urgent",
        "pending",
    )
    assert _kinds(client, job["id"]) == ["created", "edited"]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"skill": "electrical"}, "skill_mismatch"),
        ({"duration_min": 480}, "schedule_conflict"),  # past the end of the shift
        (
            {
                "window_start": "2030-01-07T13:00:00+03:00",
                "window_end": "2030-01-07T15:00:00+03:00",
            },
            "schedule_conflict",
        ),
    ],
)
def test_a_booked_job_edit_must_still_fit_its_booking(
    client: TestClient, changes: dict[str, Any], code: str
) -> None:
    _, job_id = _booked(client, start=ELEVEN)
    body = {"title": "Boiler service", "skill": "hvac", "duration_min": 60, **changes}
    r = client.put(f"/v1/jobs/{job_id}", json=body)
    assert (r.status_code, r.json()["code"]) == (409, code)
    assert client.get(f"/v1/jobs/{job_id}").json()["duration_min"] == 60


def test_a_booked_job_keeps_its_booking_through_a_harmless_edit(client: TestClient) -> None:
    technician_id, job_id = _booked(client)
    r = client.put(
        f"/v1/jobs/{job_id}",
        json={"title": "Boiler service", "skill": "hvac", "customer_phone": "555 0101"},
    )
    assert r.status_code == 200
    assert (r.json()["technician_id"], r.json()["status"]) == (technician_id, "assigned")


def test_finished_work_cannot_be_rewritten_or_removed(client: TestClient) -> None:
    _, job_id = _booked(client)
    client.post(f"/v1/jobs/{job_id}/transition", json={"to": "completed"})
    edit = client.put(f"/v1/jobs/{job_id}", json={"title": "x", "skill": "hvac"})
    removal = client.delete(f"/v1/jobs/{job_id}")
    assert edit.status_code == removal.status_code == 409


def test_a_job_is_removed_only_once_nobody_is_booked_on_it(client: TestClient) -> None:
    _, job_id = _booked(client)
    r = client.delete(f"/v1/jobs/{job_id}")
    assert (r.status_code, r.json()["code"]) == (409, "invalid_transition")
    client.post(f"/v1/jobs/{job_id}/unassign")
    assert client.delete(f"/v1/jobs/{job_id}").status_code == 204
    assert client.get("/v1/jobs").json() == []
    assert client.get(f"/v1/jobs/{job_id}").status_code == 404
    assert client.delete(f"/v1/jobs/{job_id}").status_code == 404
