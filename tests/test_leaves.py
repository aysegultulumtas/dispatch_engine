"""The office sets breaks, weekly days off and leave; what is booked in the way is named,
and goes back to the queue only when the office says so."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.domain import day_bounds, local_day
from dispatch_engine.infra.accounts import Account, InMemoryAccountStore, Role, hash_password

ADA = {"name": "Ada", "max_jobs": 5, "skills": ["hvac"]}
MONDAY = "2030-01-07T00:00:00+03:00"
TUESDAY = "2030-01-08T00:00:00+03:00"
NINE = "2030-01-07T09:00:00+03:00"
NOON = "2030-01-07T12:00:00+03:00"
ALL_MONDAY = {"starts_at": MONDAY, "ends_at": TUESDAY}


def _technician(client: TestClient, **changes: Any) -> str:
    r = client.post("/v1/technicians", json={**ADA, **changes})
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def _assign(client: TestClient, technician_id: str, start: str, title: str = "Boiler") -> Any:
    job = client.post("/v1/jobs", json={"title": title, "skill": "hvac"}).json()
    body = {"technician_id": technician_id, "scheduled_start": start}
    return client.post(f"/v1/jobs/{job['id']}/assign", json=body)


def _leaves(client: TestClient) -> list[dict[str, Any]]:
    [technician] = client.get("/v1/technicians").json()
    return list(technician["leaves"])


def test_leave_keeps_work_away_until_it_is_taken_back(client: TestClient) -> None:
    ada = _technician(client)
    r = client.post(f"/v1/technicians/{ada}/leaves", json=ALL_MONDAY)
    assert r.status_code == 201
    leave = r.json()
    assert _leaves(client) == [leave]
    assert datetime.fromisoformat(leave["starts_at"]) == datetime.fromisoformat(MONDAY)
    assert set(leave) == {"id", "starts_at", "ends_at"}  # never a reason

    refused = _assign(client, ada, NINE)
    assert (refused.status_code, refused.json()["code"]) == (409, "on_leave")
    assert _assign(client, ada, "2030-01-08T09:00:00+03:00").status_code == 200

    url = f"/v1/technicians/{ada}/leaves/{leave['id']}"
    assert client.delete(url).status_code == 204
    assert client.delete(url).status_code == 404
    assert _leaves(client) == []
    assert _assign(client, ada, NINE).status_code == 200


def test_booked_work_is_named_and_goes_back_only_when_told_to(client: TestClient) -> None:
    ada = _technician(client)
    job = _assign(client, ada, NINE, "Boiler service").json()
    kept = _assign(client, ada, "2030-01-08T09:00:00+03:00").json()

    r = client.post(f"/v1/technicians/{ada}/leaves", json=ALL_MONDAY)
    assert (r.status_code, r.json()["code"]) == (409, "booked_during_leave")
    assert r.json()["jobs"] == [
        {"id": job["id"], "title": "Boiler service", "scheduled_start": job["scheduled_start"]}
    ]
    assert _leaves(client) == []

    r = client.post(f"/v1/technicians/{ada}/leaves", json={**ALL_MONDAY, "release_jobs": True})
    assert r.status_code == 201
    back = client.get(f"/v1/jobs/{job['id']}").json()
    assert (back["status"], back["technician_id"], back["scheduled_start"]) == (
        "pending",
        None,
        None,
    )
    assert client.get(f"/v1/jobs/{kept['id']}").json()["status"] == "assigned"
    last = client.get(f"/v1/jobs/{job['id']}/events").json()[-1]
    assert (last["from_status"], last["to_status"]) == ("assigned", "pending")
    assert last["from_technician_id"] == ada  # so it also reaches her own screen


def test_work_under_way_stops_the_leave(client: TestClient) -> None:
    ada = _technician(client)
    job = _assign(client, ada, NINE).json()
    client.post(f"/v1/jobs/{job['id']}/transition", json={"to": "en_route"})
    r = client.post(f"/v1/technicians/{ada}/leaves", json={**ALL_MONDAY, "release_jobs": True})
    assert (r.status_code, r.json()["code"]) == (409, "under_way_during_leave")
    assert [j["id"] for j in r.json()["jobs"]] == [job["id"]]
    assert client.get(f"/v1/jobs/{job['id']}").json()["status"] == "en_route"


def test_a_break_and_days_off_are_part_of_the_technician(client: TestClient) -> None:
    hours = {"break_start": "12:00", "break_end": "13:00", "days_off": [7, 6]}
    ada = _technician(client, **hours)
    [read] = client.get("/v1/technicians").json()
    assert (read["break_start"], read["break_end"]) == ("12:00:00", "13:00:00")
    assert read["days_off"] == [6, 7]

    refused = _assign(client, ada, NOON)
    assert (refused.status_code, refused.json()["code"]) == (409, "on_break")
    sunday = _assign(client, ada, "2030-01-06T09:00:00+03:00")
    assert (sunday.status_code, sunday.json()["code"]) == (409, "on_leave")

    client.put(f"/v1/technicians/{ada}", json=ADA)  # a replacement: what is left out is gone
    [read] = client.get("/v1/technicians").json()
    assert (read["break_start"], read["break_end"], read["days_off"]) == (None, None, [])


def test_hours_over_booked_work_are_refused_and_the_work_named(client: TestClient) -> None:
    ada = _technician(client)
    job = _assign(client, ada, NOON, "Noon job").json()
    for changes, code in (
        ({"break_start": "12:00", "break_end": "13:00"}, "on_break"),
        ({"days_off": [1]}, "on_leave"),
        ({"shift_end": "12:30"}, "schedule_conflict"),
    ):
        r = client.put(f"/v1/technicians/{ada}", json={**ADA, **changes})
        assert (r.status_code, r.json()["code"]) == (409, code)
        assert [j["id"] for j in r.json()["jobs"]] == [job["id"]]
        assert "Noon job" in r.json()["detail"]


def test_other_refusals_name_no_jobs(client: TestClient) -> None:
    ada = _technician(client, skills=["plumbing"])
    assert set(_assign(client, ada, NINE).json()) == {"detail", "code"}


@pytest.mark.parametrize(
    "changes",
    [
        {"break_start": "12:00"},
        {"break_start": "13:00", "break_end": "12:00"},
        {"break_start": "07:00", "break_end": "09:00"},
        {"break_start": "12:00+03:00", "break_end": "13:00+03:00"},
        {"days_off": [0]},
        {"days_off": [8]},
    ],
)
def test_impossible_hours(client: TestClient, changes: dict[str, Any]) -> None:
    assert client.post("/v1/technicians", json={**ADA, **changes}).status_code == 422


def test_impossible_leave(client: TestClient) -> None:
    ada = _technician(client)
    midnight, _ = day_bounds(local_day(datetime.now(UTC)))
    for starts_at, ends_at in (
        (TUESDAY, MONDAY),
        (MONDAY, MONDAY),
        ("2030-01-07T00:00:00", "2030-01-08T00:00:00"),
        ("9999-12-30T00:00:00Z", "9999-12-31T00:00:00Z"),
        # Over before today began: a mistyped year, not a plan.
        ((midnight - timedelta(days=365)).isoformat(), midnight.isoformat()),
    ):
        body = {"starts_at": starts_at, "ends_at": ends_at}
        r = client.post(f"/v1/technicians/{ada}/leaves", json=body)
        assert r.status_code == 422, body
    today = {
        "starts_at": midnight.isoformat(),
        "ends_at": (midnight + timedelta(hours=1)).isoformat(),
    }
    assert client.post(f"/v1/technicians/{ada}/leaves", json=today).status_code == 201


def test_leave_belongs_to_its_technician(client: TestClient) -> None:
    ada, bob = _technician(client), _technician(client, name="Bob")
    leave = client.post(f"/v1/technicians/{ada}/leaves", json=ALL_MONDAY).json()
    assert client.delete(f"/v1/technicians/{bob}/leaves/{leave['id']}").status_code == 404
    nobody = "00000000-0000-0000-0000-000000000000"
    assert client.post(f"/v1/technicians/{nobody}/leaves", json=ALL_MONDAY).status_code == 404


def test_only_the_office_sets_leave(
    app: FastAPI, client: TestClient, accounts: InMemoryAccountStore
) -> None:
    from uuid import UUID

    ada = _technician(client)
    password = "correct horse battery"
    account = Account("ada@example.com", "Ada", Role.TECHNICIAN, technician_id=UUID(ada))
    asyncio.run(accounts.add(account, hash_password(password)))
    with TestClient(app, base_url="https://testserver") as phone:
        phone.post("/v1/auth/login", json={"email": "ada@example.com", "password": password})
        r = phone.post(f"/v1/technicians/{ada}/leaves", json=ALL_MONDAY)
    assert r.status_code == 403


def test_a_repeated_request_adds_the_leave_once(client: TestClient) -> None:
    ada = _technician(client)
    key = {"Idempotency-Key": "leave-1"}
    url = f"/v1/technicians/{ada}/leaves"
    first = client.post(url, json=ALL_MONDAY, headers=key)
    again = client.post(url, json=ALL_MONDAY, headers=key)
    assert (first.status_code, again.json()) == (201, first.json())
    assert len(_leaves(client)) == 1
