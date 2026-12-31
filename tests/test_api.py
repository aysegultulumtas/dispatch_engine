from datetime import datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient

from dispatch_engine.domain import OPERATING_TZ


def _technician(client: TestClient, name: str = "Ada", max_jobs: int = 1) -> dict:
    r = client.post(
        "/v1/technicians", json={"name": name, "max_jobs": max_jobs, "skills": ["hvac"]}
    )
    assert r.status_code == 201
    return r.json()


def _job(client: TestClient, skill: str = "hvac") -> dict:
    r = client.post("/v1/jobs", json={"title": "Fix AC", "skill": skill})
    assert r.status_code == 201
    return r.json()


def test_health(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"


def test_cors_exposes_headers_the_browser_ui_reads(client: TestClient) -> None:
    # The UI reads the cursor, the request id and the 429 back-off from JS; a
    # header the CORS layer does not expose is invisible to fetch() in a browser.
    r = client.get("/health", headers={"Origin": "http://localhost:8080"})
    exposed = {h.strip() for h in r.headers["access-control-expose-headers"].split(",")}
    assert {"X-Request-ID", "X-Next-Cursor", "Retry-After"} <= exposed


def test_malformed_payload_returns_422(client: TestClient) -> None:
    r = client.post("/v1/technicians", json={"name": "Ada", "max_jobs": -1, "skills": []})
    assert r.status_code == 422


def test_dispatch_and_complete_flow(client: TestClient) -> None:
    tech, job = _technician(client), _job(client)
    r = client.post(f"/v1/jobs/{job['id']}/dispatch")
    assert r.status_code == 200
    assert r.json()["status"] == "assigned"
    assert r.json()["technician_id"] == tech["id"]
    assert client.get("/v1/technicians").json()[0]["load"] == 1
    r = client.post(f"/v1/jobs/{job['id']}/complete")
    assert r.json()["status"] == "completed"
    assert client.get("/v1/technicians").json()[0]["load"] == 0


def test_rule_violation_returns_409(client: TestClient) -> None:
    _technician(client, max_jobs=1)
    first, second = _job(client), _job(client)
    client.post(f"/v1/jobs/{first['id']}/dispatch")
    r = client.post(f"/v1/jobs/{second['id']}/dispatch")
    assert r.status_code == 409
    assert "no technician available" in r.json()["detail"]
    assert client.post(f"/v1/jobs/{second['id']}/complete").status_code == 409


def test_unknown_job_returns_404(client: TestClient) -> None:
    assert client.get("/v1/jobs/00000000-0000-0000-0000-000000000000").status_code == 404


def _tomorrow(hour: int, minute: int = 0) -> str:
    day = datetime.now(OPERATING_TZ).date() + timedelta(days=1)
    return datetime.combine(day, time(hour, minute), OPERATING_TZ).isoformat()


def test_job_with_schedule_fields_round_trips(client: TestClient) -> None:
    payload = {
        "title": "Boiler service",
        "skill": "hvac",
        "priority": "urgent",
        "duration_min": 45,
        "window_start": _tomorrow(10),
        "window_end": _tomorrow(12),
        "lat": 40.99,
        "lng": 29.03,
        "address": "Moda Cd. 12, Kadıköy",
        "customer_name": "Deniz K.",
        "customer_phone": "+90 000 555 01 01",
        "notes": "Ring twice",
    }
    body = client.post("/v1/jobs", json=payload).json()
    assert {k: body[k] for k in ("priority", "duration_min", "lat", "address")} == {
        "priority": "urgent",
        "duration_min": 45,
        "lat": 40.99,
        "address": "Moda Cd. 12, Kadıköy",
    }
    assert body["status"] == "pending" and body["scheduled_start"] is None


@pytest.mark.parametrize(
    "extra",
    [
        {"lat": 41.0},  # lng missing
        {"window_start": "2026-12-07T10:00:00+03:00"},  # end missing
        {"window_start": "2026-12-07T12:00:00+03:00", "window_end": "2026-12-07T10:00:00+03:00"},
        {"window_start": "2026-12-07T10:00:00", "window_end": "2026-12-07T12:00:00"},  # naive
        {"priority": "asap"},
        {"duration_min": 0},
    ],
)
def test_inconsistent_job_payload_is_422(client: TestClient, extra: dict) -> None:
    assert client.post("/v1/jobs", json={"title": "X", "skill": "hvac", **extra}).status_code == 422


def test_quick_dispatch_books_the_earliest_slot(client: TestClient) -> None:
    _technician(client)
    job = client.post(
        "/v1/jobs",
        json={
            "title": "AC",
            "skill": "hvac",
            "window_start": _tomorrow(13),
            "window_end": _tomorrow(15),
        },
    ).json()
    body = client.post(f"/v1/jobs/{job['id']}/dispatch").json()
    assert datetime.fromisoformat(body["scheduled_start"]) == datetime.fromisoformat(_tomorrow(13))


def test_manual_assign_move_and_unassign(client: TestClient) -> None:
    tech = _technician(client, max_jobs=3)
    first, second = _job(client), _job(client)
    r = client.post(
        f"/v1/jobs/{first['id']}/assign",
        json={"technician_id": tech["id"], "scheduled_start": _tomorrow(9)},
    )
    assert r.status_code == 200 and r.json()["status"] == "assigned"

    clash = client.post(
        f"/v1/jobs/{second['id']}/assign",
        json={"technician_id": tech["id"], "scheduled_start": _tomorrow(9, 30)},
    )
    assert clash.status_code == 409
    assert clash.json()["code"] == "schedule_conflict"
    assert "busy with 'Fix AC'" in clash.json()["detail"]

    moved = client.post(
        f"/v1/jobs/{first['id']}/assign",
        json={"technician_id": tech["id"], "scheduled_start": _tomorrow(14)},
    )
    assert moved.json()["scheduled_end"] is not None
    assert client.get(f"/v1/jobs/{first['id']}/events").json()[-1]["kind"] == "rescheduled"

    back = client.post(f"/v1/jobs/{first['id']}/unassign").json()
    assert (back["status"], back["technician_id"]) == ("pending", None)


def test_assign_outside_shift_is_409_with_reason(client: TestClient) -> None:
    tech, job = _technician(client), _job(client)
    r = client.post(
        f"/v1/jobs/{job['id']}/assign",
        json={"technician_id": tech["id"], "scheduled_start": _tomorrow(20)},
    )
    assert r.status_code == 409
    assert "shift is 08:00–17:00" in r.json()["detail"]


def test_field_lifecycle_through_transitions(client: TestClient) -> None:
    _technician(client)
    job = _job(client)
    client.post(f"/v1/jobs/{job['id']}/dispatch")
    for status in ("en_route", "on_site", "completed"):
        r = client.post(f"/v1/jobs/{job['id']}/transition", json={"to": status})
        assert r.status_code == 200 and r.json()["status"] == status
    again = client.post(f"/v1/jobs/{job['id']}/transition", json={"to": "cancelled"})
    assert (again.status_code, again.json()["code"]) == (409, "invalid_transition")
    assert (
        client.post(f"/v1/jobs/{job['id']}/transition", json={"to": "pending"}).status_code == 422
    )


def test_technician_with_shift_and_home(client: TestClient) -> None:
    body = client.post(
        "/v1/technicians",
        json={
            "name": "Ada",
            "max_jobs": 4,
            "skills": ["hvac"],
            "home_lat": 41.0,
            "home_lng": 29.0,
            "shift_start": "09:30",
            "shift_end": "18:00",
        },
    ).json()
    assert (body["shift_start"], body["shift_end"], body["active"]) == (
        "09:30:00",
        "18:00:00",
        True,
    )
    bad = client.post(
        "/v1/technicians",
        json={
            "name": "B",
            "max_jobs": 1,
            "skills": ["x"],
            "shift_start": "18:00",
            "shift_end": "09:00",
        },
    )
    assert bad.status_code == 422


def test_day_filter_returns_the_queue_and_that_days_schedule(client: TestClient) -> None:
    tech = _technician(client, max_jobs=5)
    tomorrow = (datetime.now(OPERATING_TZ) + timedelta(days=1)).date()
    later = tomorrow + timedelta(days=1)
    pending, booked, booked_later = _job(client), _job(client), _job(client)
    for job, day in ((booked, tomorrow), (booked_later, later)):
        client.post(
            f"/v1/jobs/{job['id']}/assign",
            json={
                "technician_id": tech["id"],
                "scheduled_start": datetime.combine(day, time(9), OPERATING_TZ).isoformat(),
            },
        )
    ids = {j["id"] for j in client.get(f"/v1/jobs?day={tomorrow.isoformat()}").json()}
    assert ids == {pending["id"], booked["id"]}
    assert len(client.get("/v1/jobs").json()) == 3  # no filter: everything
    assert client.get("/v1/jobs?day=tomorrow").status_code == 422


def test_ready_does_not_say_why_a_dependency_is_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Down:
        def connect(self) -> None:
            raise OSError("could not connect to db-host.internal:5432 as user dispatch")

    monkeypatch.setattr("dispatch_engine.api.app.db_engine", Down())
    r = client.get("/ready")  # open to anyone
    assert r.status_code == 503
    assert r.json()["database"] == "unavailable"
    assert "db-host" not in r.text


def test_the_job_list_can_be_narrowed(client: TestClient) -> None:
    ada, bob = _technician(client, "Ada", 5)["id"], _technician(client, "Bob", 5)["id"]
    customer = client.post("/v1/customers", json={"name": "Deniz"}).json()["id"]
    jobs = {}
    for title, who, at in (("a", ada, 9), ("b", bob, 9), ("c", ada, 13)):
        body = {"title": title, "skill": "hvac", "customer_id": customer if title != "b" else None}
        jobs[title] = client.post("/v1/jobs", json=body).json()["id"]
        slot = {"technician_id": who, "scheduled_start": _tomorrow(at)}
        assert client.post(f"/v1/jobs/{jobs[title]}/assign", json=slot).status_code == 200
    client.post(f"/v1/jobs/{jobs['c']}/complete")
    client.post("/v1/jobs", json={"title": "waiting", "skill": "hvac"})

    def titles(**params: object) -> str:
        r = client.get("/v1/jobs", params=params)  # type: ignore[arg-type]
        assert r.status_code == 200, r.text
        return " ".join(j["title"] for j in r.json())

    assert titles(status="pending") == "waiting"
    assert titles(status=["assigned", "completed"]) == "a b c"
    assert titles(technician_id=ada) == "a c"
    assert titles(technician_id=ada, status="assigned") == "a"
    assert titles(customer_id=customer, status="completed") == "c"
    today = datetime.now(OPERATING_TZ).date()
    tomorrow = today + timedelta(days=1)
    assert titles(**{"from": tomorrow}) == "a b c"  # a waiting job's day is the day it was asked
    assert titles(**{"from": today, "to": today}) == "waiting"
    assert titles(**{"to": today - timedelta(days=1)}) == ""
    for bad in ({"status": "done"}, {"technician_id": "ada"}, {"from": "0001-01-01"}):
        assert client.get("/v1/jobs", params=bad).status_code == 422
