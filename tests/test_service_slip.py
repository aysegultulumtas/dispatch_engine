"""The service slip: what a visit did, filed by whoever did it, printed with the
firm's details."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

REPORT = {"work_done": "Cleaned the burner", "device": "Baymak 24 kW", "fee_kurus": 125_000}
COMPANY = {"name": "Ada Klima", "address": "Çankaya, Ankara", "phone": "0312 000 00 00"}
PASSWORD = "correct horse battery"


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _technician(client: TestClient, name: str = "ada") -> str:
    body = {"name": name, "max_jobs": 5, "skills": ["hvac"]}
    return str(client.post("/v1/technicians", json=body).json()["id"])


def _job(client: TestClient) -> str:
    return str(client.post("/v1/jobs", json={"title": "No heat", "skill": "hvac"}).json()["id"])


def _on_site(client: TestClient, technician_id: str) -> str:
    """A job the technician has arrived at."""
    job_id = _job(client)
    assert client.post(f"/v1/jobs/{job_id}/dispatch").json()["technician_id"] == technician_id
    for step in ("en_route", "on_site"):
        assert client.post(f"/v1/jobs/{job_id}/transition", json={"to": step}).status_code == 200
    return job_id


def _file(client: TestClient, job_id: str, **changes: Any) -> Any:
    return client.put(f"/v1/jobs/{job_id}/report", json=REPORT | changes)


def test_a_visit_is_reported_and_printed_with_the_firms_details(client: TestClient) -> None:
    ada = _technician(client)
    job_id = _on_site(client, ada)

    empty = client.get(f"/v1/jobs/{job_id}/slip").json()
    assert (empty["company"], empty["job"]["report"], empty["technician_name"]) == (
        None,
        None,
        "ada",
    )

    assert client.put("/v1/company", json=COMPANY).status_code == 200
    assert _file(client, job_id).status_code == 200
    done = client.post(f"/v1/jobs/{job_id}/transition", json={"to": "completed"}).json()

    slip = client.get(f"/v1/jobs/{job_id}/slip").json()
    assert slip["company"] == COMPANY | {"email": None, "slip_note": None}
    assert slip["job"]["report"] == REPORT | {"under_warranty": False}
    assert slip["job"]["completed_at"] == done["completed_at"] is not None
    kinds = [e["kind"] for e in client.get(f"/v1/jobs/{job_id}/events").json()]
    assert kinds.count("reported") == 1


def test_a_finished_visits_report_can_be_corrected(client: TestClient) -> None:
    job_id = _on_site(client, _technician(client))
    client.post(f"/v1/jobs/{job_id}/transition", json={"to": "completed"})

    assert _file(client, job_id).status_code == 200
    fixed = _file(client, job_id, work_done="  Changed the pump  ", device=" ")

    assert fixed.json()["report"]["work_done"] == "Changed the pump"
    assert fixed.json()["report"]["device"] is None


def test_there_is_nothing_to_report_before_the_technician_arrives(client: TestClient) -> None:
    _technician(client)
    job_id = _job(client)

    refused = _file(client, job_id)

    assert (refused.status_code, refused.json()["code"]) == (409, "invalid_transition")


def test_a_warranty_repair_carries_no_fee(client: TestClient) -> None:
    job_id = _on_site(client, _technician(client))

    charged = _file(client, job_id, under_warranty=True)
    free = _file(client, job_id, under_warranty=True, fee_kurus=None)

    assert (charged.status_code, charged.json()["code"]) == (409, "charged_under_warranty")
    assert free.json()["report"]["under_warranty"] is True


@pytest.mark.parametrize(
    "bad",
    [{"work_done": "   "}, {"fee_kurus": -1}, {"fee_kurus": 12.5}, {"work_done": "x" * 2001}],
)
def test_a_malformed_report_is_refused(client: TestClient, bad: dict[str, Any]) -> None:
    job_id = _on_site(client, _technician(client))
    assert _file(client, job_id, **bad).status_code == 422


def test_a_technician_reports_only_their_own_visit(client: TestClient, browser: TestClient) -> None:
    ada = _technician(client)
    mine = _on_site(client, ada)
    theirs = str(uuid4())
    login = {"email": "ada@pilot.test", "password": PASSWORD}
    assert client.put(f"/v1/technicians/{ada}/login", json=login).status_code == 200
    bob = _technician(client, "bob")
    other = _job(client)
    client.post(
        f"/v1/jobs/{other}/assign",
        json={"technician_id": bob, "scheduled_start": "2099-01-05T09:00:00+03:00"},
    )
    assert browser.post("/v1/auth/login", json=login).status_code == 200

    assert _file(browser, mine).status_code == 200
    assert browser.get(f"/v1/jobs/{mine}/slip").status_code == 200
    for job_id in (other, theirs):
        assert _file(browser, job_id).status_code == 404
        assert browser.get(f"/v1/jobs/{job_id}/slip").status_code == 404
    # The firm's details are the office's to change.
    assert browser.get("/v1/company").status_code == 403
    assert browser.put("/v1/company", json=COMPANY).status_code == 403


def test_nobody_reads_a_slip_without_signing_in(client: TestClient, browser: TestClient) -> None:
    job_id = _on_site(client, _technician(client))
    assert browser.get(f"/v1/jobs/{job_id}/slip").status_code == 401
    assert browser.get("/v1/company").status_code == 401
