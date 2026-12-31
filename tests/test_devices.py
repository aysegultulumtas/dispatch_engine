"""Customers' appliances and their periodic maintenance: what is due, and how a
finished maintenance visit moves the date."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.domain import add_months, local_day

PASSWORD = "correct horse battery"


def today() -> date:
    return local_day(datetime.now(UTC))


def _customer(client: TestClient, name: str = "Ayşe Kaya") -> str:
    body = {"name": name, "phone": "0532 000 00 01", "address": "Ayrancı, Ankara"}
    return str(client.post("/v1/customers", json=body).json()["id"])


def _device(client: TestClient, customer_id: str, **fields: Any) -> dict[str, Any]:
    body = {"customer_id": customer_id, "name": "Baymak 24 kW", "skill": "hvac"} | fields
    created = client.post("/v1/devices", json=body)
    assert created.status_code == 201, created.text
    device: dict[str, Any] = created.json()
    return device


def _technician(client: TestClient) -> str:
    body = {"name": "ada", "max_jobs": 5, "skills": ["hvac"]}
    return str(client.post("/v1/technicians", json=body).json()["id"])


def _visit(client: TestClient, owner: str, device: str, **fields: Any) -> Any:
    body = {
        "title": "Annual service",
        "skill": "hvac",
        "customer_id": owner,
        "device_id": device,
        "maintenance": True,
    }
    return client.post("/v1/jobs", json=body | fields)


def _finish(client: TestClient, job_id: str) -> None:
    assert client.post(f"/v1/jobs/{job_id}/dispatch").status_code == 200
    done = client.post(f"/v1/jobs/{job_id}/transition", json={"to": "completed"})
    assert done.status_code == 200, done.text


def _due(client: TestClient, **params: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = client.get("/v1/maintenance", params=params).json()
    return items


def _stored(client: TestClient, device_id: str) -> dict[str, Any]:
    return next(d for d in client.get("/v1/devices").json() if d["id"] == device_id)


def test_a_device_comes_due_an_interval_after_its_last_maintenance(client: TestClient) -> None:
    ayse, can = _customer(client), _customer(client, "Can Er")
    boiler = _device(client, ayse, serial_number="SN-1", last_maintenance_on="2025-03-10")
    _device(client, can, name="Daikin klima")

    assert (boiler["interval_months"], boiler["next_due_on"]) == (12, "2026-03-10")
    assert boiler["label"] == "Baymak 24 kW · SN-1"
    listed = client.get("/v1/devices", params={"customer_id": ayse}).json()
    assert [d["id"] for d in listed] == [boiler["id"]]


@pytest.mark.parametrize(
    ("day", "months", "expected"),
    [
        (date(2026, 1, 31), 1, date(2026, 2, 28)),
        (date(2028, 1, 31), 1, date(2028, 2, 29)),
        (date(2026, 8, 31), 6, date(2027, 2, 28)),
        (date(2026, 12, 15), 1, date(2027, 1, 15)),
        (date(2026, 3, 10), 24, date(2028, 3, 10)),
    ],
)
def test_months_are_added_on_the_calendar(day: date, months: int, expected: date) -> None:
    assert add_months(day, months) == expected


def test_the_list_holds_what_is_due_oldest_first(client: TestClient) -> None:
    ayse = _customer(client)
    soon = _device(client, ayse, name="soon", next_due_on=str(today() + timedelta(days=20)))
    late = _device(client, ayse, name="late", next_due_on=str(today() - timedelta(days=40)))
    _device(client, ayse, name="later", next_due_on=str(today() + timedelta(days=90)))
    _device(client, ayse, name="not tracked")

    assert [i["device"]["id"] for i in _due(client)] == [late["id"], soon["id"]]
    assert _due(client)[0]["customer"]["name"] == "Ayşe Kaya"
    assert len(_due(client, by=str(today() + timedelta(days=120)))) == 3


def test_a_finished_maintenance_visit_sets_the_next_date(client: TestClient) -> None:
    _technician(client)
    ayse = _customer(client)
    boiler = _device(client, ayse, interval_months=6, next_due_on=str(today()))
    job = _visit(client, ayse, boiler["id"]).json()
    assert (job["device_id"], job["device_label"], job["maintenance"]) == (
        boiler["id"],
        "Baymak 24 kW",
        True,
    )

    assert _due(client)[0]["job"] == {
        "id": job["id"],
        "status": "pending",
        "scheduled_start": None,
    }
    _finish(client, job["id"])

    stored = _stored(client, boiler["id"])
    assert stored["last_maintenance_on"] == str(today())
    assert stored["next_due_on"] == str(add_months(today(), 6))
    assert _due(client) == []


def test_a_repair_visit_leaves_the_date_alone(client: TestClient) -> None:
    _technician(client)
    ayse = _customer(client)
    boiler = _device(client, ayse, next_due_on=str(today()))
    _finish(client, _visit(client, ayse, boiler["id"], maintenance=False).json()["id"])

    assert _stored(client, boiler["id"])["next_due_on"] == str(today())
    assert _due(client)[0]["job"] is None


def test_a_job_takes_only_its_own_customers_device(client: TestClient) -> None:
    ayse, can = _customer(client), _customer(client, "Can Er")
    boiler = _device(client, ayse)

    other = _visit(client, can, boiler["id"])
    assert (other.status_code, other.json()["code"]) == (409, "device_not_of_customer")
    nobody = _visit(client, ayse, boiler["id"], customer_id=None)
    assert nobody.status_code == 409
    assert _visit(client, ayse, "0" * 32).status_code == 404
    bare = client.post("/v1/jobs", json={"title": "x", "skill": "hvac", "maintenance": True})
    assert bare.status_code == 422


def test_editing_keeps_a_date_typed_by_hand(client: TestClient) -> None:
    boiler = _device(client, _customer(client), last_maintenance_on="2025-03-10")
    url = f"/v1/devices/{boiler['id']}"
    body = {k: boiler[k] for k in ("name", "skill", "interval_months", "last_maintenance_on")}

    halved = client.put(url, json=body | {"next_due_on": "2026-03-10", "interval_months": 6})
    assert halved.json()["next_due_on"] == "2025-09-10"
    typed = client.put(url, json=body | {"next_due_on": "2026-05-01"})
    assert typed.json()["next_due_on"] == "2026-05-01"
    cleared = client.put(url, json=body | {"next_due_on": None})
    assert cleared.json()["next_due_on"] == "2026-03-10"
    stopped = client.put(url, json=body | {"next_due_on": "2026-03-10", "interval_months": None})
    assert stopped.json()["next_due_on"] is None


def test_a_corrected_serial_number_reaches_the_waiting_job(client: TestClient) -> None:
    ayse = _customer(client)
    boiler = _device(client, ayse, serial_number="SN-1")
    job = _visit(client, ayse, boiler["id"]).json()

    client.put(
        f"/v1/devices/{boiler['id']}",
        json={"name": "Baymak 24 kW", "skill": "hvac", "serial_number": "SN-2"},
    )

    assert client.get(f"/v1/jobs/{job['id']}").json()["device_label"] == "Baymak 24 kW · SN-2"


def test_a_removed_device_stays_on_its_jobs(client: TestClient) -> None:
    _technician(client)
    ayse = _customer(client)
    boiler = _device(client, ayse, next_due_on=str(today()))
    job = _visit(client, ayse, boiler["id"]).json()

    assert client.delete(f"/v1/devices/{boiler['id']}").status_code == 204

    assert _due(client) == []
    edited = client.put(
        f"/v1/jobs/{job['id']}",
        json={
            "title": "Annual service, bring a filter",
            "skill": "hvac",
            "customer_id": ayse,
            "device_id": boiler["id"],
            "maintenance": True,
        },
    )
    assert edited.json()["device_label"] == "Baymak 24 kW"
    _finish(client, job["id"])


def test_removing_a_customer_takes_their_devices_along(client: TestClient) -> None:
    ayse = _customer(client)
    _device(client, ayse, next_due_on=str(today()))

    assert client.delete(f"/v1/customers/{ayse}").status_code == 204

    assert (_due(client), client.get("/v1/devices").json()) == ([], [])


def test_a_technician_sees_the_device_on_their_job_only(
    client: TestClient, browser: TestClient
) -> None:
    ada = _technician(client)
    ayse = _customer(client)
    boiler = _device(client, ayse, serial_number="SN-1")
    job = _visit(client, ayse, boiler["id"]).json()
    client.post(f"/v1/jobs/{job['id']}/dispatch")
    login = {"email": "ada@pilot.test", "password": PASSWORD}
    assert client.put(f"/v1/technicians/{ada}/login", json=login).status_code == 200
    assert browser.post("/v1/auth/login", json=login).status_code == 200

    mine = browser.get("/v1/me/jobs").json()
    assert mine[0]["device_label"] == "Baymak 24 kW · SN-1"
    assert browser.get("/v1/devices").status_code == 403
    assert browser.get("/v1/maintenance").status_code == 403


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def test_the_maintenance_list_goes_on_past_its_first_page(client: TestClient) -> None:
    """It used to stop at 200 devices without saying so."""
    ayse = _customer(client)
    same_day = str(today() + timedelta(days=3))
    for n in range(5):
        _device(client, ayse, name=f"d{n}", next_due_on=same_day)
    first = _device(client, ayse, name="late", next_due_on=str(today() - timedelta(days=1)))

    seen: list[str] = []
    params: dict[str, str | int] = {"limit": 2}
    while True:
        page = client.get("/v1/maintenance", params=params)
        assert page.status_code == 200 and len(page.json()) == 2
        seen += [item["device"]["id"] for item in page.json()]
        if (cursor := page.headers.get("X-Next-Cursor")) is None:
            break
        params["cursor"] = cursor
    assert len(seen) == len(set(seen)) == 6  # none twice, none lost among equal dates
    assert seen[0] == first["id"]
