"""Input that cannot be stored or planned is refused at the door with a 4xx.

Each case here once answered 500, and a job dated year 9999 did worse: it was
accepted, and then every batch run failed until the data was wiped."""

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.infra.accounts import Account, InMemoryAccountStore, Role, hash_password

JOB = {"title": "Fix AC", "skill": "hvac"}
TECH = {"name": "Ada", "max_jobs": 2, "skills": ["hvac"]}
NUL = "a\u0000b"
JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize(
    "field", ["title", "skill", "address", "customer_name", "customer_phone", "notes"]
)
def test_job_text_the_database_cannot_store(client: TestClient, field: str) -> None:
    assert client.post("/v1/jobs", json={**JOB, field: NUL}).status_code == 422


@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("/v1/technicians", {**TECH, "name": NUL}),
        ("/v1/technicians", {**TECH, "skills": [NUL]}),
        ("/v1/auth/login", {"email": NUL, "password": "x"}),
    ],
)
def test_other_text_the_database_cannot_store(
    client: TestClient, url: str, body: dict[str, Any]
) -> None:
    assert client.post(url, json=body).status_code == 422


@pytest.mark.parametrize(
    "raw",
    [
        b'{"title":"\\ud800","skill":"hvac"}',  # half of a surrogate pair
        b'{"title":"t","skill":"hvac","lat":NaN,"lng":1}',
        b'{"title":"t","skill":"hvac","lat":Infinity,"lng":1}',
        b'{"title":"t","skill":"hvac","duration_min":1e999}',
    ],
)
def test_values_that_cannot_even_be_echoed_back(client: TestClient, raw: bytes) -> None:
    r = client.post("/v1/jobs", content=raw, headers=JSON)
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"]  # still says what was wrong


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("9999-12-31T22:00:00Z", "9999-12-31T23:30:00Z"),
        ("0001-01-01T00:00:00+03:00", "0001-01-01T01:00:00+03:00"),
    ],
)
def test_a_window_outside_any_real_calendar(client: TestClient, start: str, end: str) -> None:
    body = {**JOB, "window_start": start, "window_end": end}
    assert client.post("/v1/jobs", json=body).status_code == 422
    assert client.get("/v1/jobs").json() == []  # nothing stored to break later runs


@pytest.mark.parametrize("when", ["9999-12-31T23:30:00Z", "0001-01-01T00:00:00+03:00"])
def test_a_booking_outside_any_real_calendar(client: TestClient, when: str) -> None:
    technician = client.post("/v1/technicians", json=TECH).json()
    job = client.post("/v1/jobs", json=JOB).json()
    body = {"technician_id": technician["id"], "scheduled_start": when}
    assert client.post(f"/v1/jobs/{job['id']}/assign", json=body).status_code == 422


@pytest.mark.parametrize("day", ["9999-12-31", "0001-01-01"])
def test_a_board_day_outside_any_real_calendar(client: TestClient, day: str) -> None:
    assert client.get(f"/v1/jobs?day={day}").status_code == 422


@pytest.mark.parametrize(
    "shift",
    [
        {"shift_start": "08:00+03:00", "shift_end": "17:00"},
        {"shift_start": "08:00+00:00", "shift_end": "17:00+00:00"},  # offset silently lost
    ],
)
def test_shift_times_are_wall_clock_times(client: TestClient, shift: dict[str, str]) -> None:
    assert client.post("/v1/technicians", json={**TECH, **shift}).status_code == 422


def test_an_api_key_outside_ascii_is_just_wrong(client: TestClient) -> None:
    r = client.get("/v1/jobs", headers={b"X-API-Key": b"\xff\xfe"})
    assert r.status_code == 401


def test_a_malformed_origin_is_a_cross_site_request(
    app: FastAPI, accounts: InMemoryAccountStore
) -> None:
    password = "correct horse battery"
    account = Account(email="d@example.com", name="D", role=Role.DISPATCHER)
    asyncio.run(accounts.add(account, hash_password(password)))
    with TestClient(app, base_url="https://testserver") as browser:
        login = {"email": "d@example.com", "password": password}
        assert browser.post("/v1/auth/login", json=login).status_code == 200
        r = browser.post("/v1/jobs", json=JOB, headers={"Origin": "http://["})
    assert r.status_code == 403


def test_a_cursor_that_was_not_issued_here(client: TestClient) -> None:
    import base64

    for stamp in ("0001-01-01T00:00:00+03:00", "2020-01-01T00:00:00"):
        raw = f"{stamp}|00000000-0000-0000-0000-000000000000".encode()
        cursor = base64.urlsafe_b64encode(raw).decode()
        assert client.get(f"/v1/jobs?cursor={cursor}").status_code == 422


@pytest.mark.parametrize(
    ("url", "position"),
    [
        ("/v1/customers", "a\x00|00000000-0000-0000-0000-000000000000"),
        ("/v1/customers", "Ayşe"),
        ("/v1/maintenance", "soon|00000000-0000-0000-0000-000000000000"),
        ("/v1/payments", "2026-12-01|00000000-0000-0000-0000-000000000000"),
        ("/v1/payments", "2026-12-01|0001-01-01T00:00:00+00:00|" + "0" * 32),
    ],
)
def test_a_position_that_does_not_fit_its_list(client: TestClient, url: str, position: str) -> None:
    import base64

    cursor = base64.urlsafe_b64encode(position.encode()).decode()
    assert client.get(url, params={"cursor": cursor}).status_code == 422


def test_a_stream_position_the_database_cannot_hold_is_refused(client: TestClient) -> None:
    assert client.get(f"/v1/events/stream?after={2**63}").status_code == 422


@pytest.mark.parametrize("header", [None, "", "abc", "\u00b2", "9" * 30, "9" * 5000])
def test_a_last_event_id_that_is_not_a_position_is_ignored(header: str | None) -> None:
    from dispatch_engine.api.routes.events import resumed_from

    assert resumed_from(header) is None
    assert resumed_from("42") == 42
