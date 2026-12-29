"""Collecting the fee of a visit: what is owed, who took the money, and what can
never happen to the books."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.domain import local_day

FEE = 125_000
PASSWORD = "correct horse battery"
TODAY = local_day(datetime.now(UTC))


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _technician(client: TestClient, name: str = "ada") -> str:
    body = {"name": name, "max_jobs": 5, "skills": ["hvac"]}
    return str(client.post("/v1/technicians", json=body).json()["id"])


def _job(client: TestClient, **fields: Any) -> str:
    body = {"title": "No heat", "skill": "hvac"} | fields
    return str(client.post("/v1/jobs", json=body).json()["id"])


def _on_site(client: TestClient, job_id: str | None = None) -> str:
    """A job the technician has arrived at, with nothing reported yet."""
    job_id = job_id or _job(client)
    assert client.post(f"/v1/jobs/{job_id}/dispatch").status_code == 200
    for step in ("en_route", "on_site"):
        assert client.post(f"/v1/jobs/{job_id}/transition", json={"to": step}).status_code == 200
    return job_id


def _report(client: TestClient, job_id: str, fee: int | None = FEE, **changes: Any) -> Any:
    body = {"work_done": "Cleaned the burner", "fee_kurus": fee} | changes
    return client.put(f"/v1/jobs/{job_id}/report", json=body)


def _charged(client: TestClient, job_id: str | None = None) -> str:
    """A finished visit with a fee to collect."""
    job_id = _on_site(client, job_id)
    assert _report(client, job_id).status_code == 200
    assert client.post(f"/v1/jobs/{job_id}/transition", json={"to": "completed"}).status_code == 200
    return job_id


def _pay(client: TestClient, job_id: str, amount: int, **fields: Any) -> Any:
    body = {"amount_kurus": amount, "method": "cash"} | fields
    return client.post(f"/v1/jobs/{job_id}/payments", json=body)


def _code(response: Any) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


def test_a_fee_is_collected_in_parts(client: TestClient) -> None:
    _technician(client)
    job_id = _charged(client)

    first = _pay(client, job_id, 100_000, method="card", note="  first half  ")
    second = _pay(client, job_id, 25_000, method="transfer", note="   ")

    assert (first.status_code, first.json()["paid_kurus"]) == (201, 100_000)
    assert second.json()["paid_kurus"] == FEE
    payments = client.get(f"/v1/jobs/{job_id}/payments").json()
    assert [(p["amount_kurus"], p["method"], p["note"], p["recorded_by"]) for p in payments] == [
        (100_000, "card", "first half", "api-key"),
        (25_000, "transfer", None, "api-key"),
    ]
    assert {p["received_on"] for p in payments} == {TODAY.isoformat()}
    history = client.get(f"/v1/jobs/{job_id}/events").json()
    assert [(e["kind"], e["note"]) for e in history if e["kind"] == "paid"] == [
        ("paid", "card 100000"),
        ("paid", "transfer 25000"),
    ]


def test_nobody_collects_more_than_is_owed(client: TestClient) -> None:
    _technician(client)
    job_id = _charged(client)
    assert _pay(client, job_id, 100_000).status_code == 201

    assert _code(_pay(client, job_id, 25_001)) == (409, "payment_exceeds_balance")
    assert _pay(client, job_id, 25_000).status_code == 201
    assert _code(_pay(client, job_id, 1)) == (409, "payment_exceeds_balance")
    assert len(client.get(f"/v1/jobs/{job_id}/payments").json()) == 2


def test_money_is_for_a_visit_with_a_fee(client: TestClient) -> None:
    _technician(client)
    waiting = _job(client)
    assert _code(_pay(client, waiting, 100)) == (409, "invalid_transition")

    visit = _on_site(client)
    assert _code(_pay(client, visit, 100)) == (409, "no_fee")  # nothing reported
    assert _report(client, visit, fee=None, under_warranty=True).status_code == 200
    assert _code(_pay(client, visit, 100)) == (409, "no_fee")
    # Paid at the door, before the job is closed.
    assert _report(client, visit).status_code == 200
    assert _pay(client, visit, FEE).status_code == 201


@pytest.mark.parametrize(
    "bad",
    [
        {"amount_kurus": 0},
        {"amount_kurus": -5},
        {"amount_kurus": 10.5},
        {"amount_kurus": 100_000_001},
        {"method": "cheque"},
        {"note": "x" * 301},
        {"received_on": "1999-12-31"},
        {"received_on": (TODAY + timedelta(days=1)).isoformat()},
    ],
)
def test_a_malformed_payment_is_refused(client: TestClient, bad: dict[str, Any]) -> None:
    _technician(client)
    job_id = _charged(client)
    body = {"amount_kurus": 100, "method": "cash"} | bad
    assert client.post(f"/v1/jobs/{job_id}/payments", json=body).status_code == 422
    assert client.get(f"/v1/jobs/{job_id}/payments").json() == []


def test_a_retried_payment_is_recorded_once(client: TestClient) -> None:
    """A lost reply must not become a second payment."""
    _technician(client)
    job_id = _charged(client)
    body = {"amount_kurus": 50_000, "method": "cash"}
    headers = {"Idempotency-Key": str(uuid4())}

    replies = [
        client.post(f"/v1/jobs/{job_id}/payments", json=body, headers=headers) for _ in range(2)
    ]

    assert [r.status_code for r in replies] == [201, 201]
    assert client.get(f"/v1/jobs/{job_id}").json()["paid_kurus"] == 50_000
    assert len(client.get(f"/v1/jobs/{job_id}/payments").json()) == 1


def test_the_books_do_not_lose_money_taken(client: TestClient) -> None:
    _technician(client)
    job_id = _on_site(client)
    assert _report(client, job_id).status_code == 200
    assert _pay(client, job_id, 40_000).status_code == 201

    for changes in ({"fee": 39_999}, {"fee": None}, {"fee": None, "under_warranty": True}):
        assert _code(_report(client, job_id, **changes)) == (409, "fee_below_paid")
    cancel = client.post(f"/v1/jobs/{job_id}/transition", json={"to": "cancelled"})
    assert _code(cancel) == (409, "job_has_payments")
    assert _report(client, job_id, fee=40_000).status_code == 200  # down to what was paid


def test_a_mistaken_payment_is_taken_back_and_the_history_keeps_it(client: TestClient) -> None:
    _technician(client)
    job_id, other = _on_site(client), _on_site(client)
    for visit in (job_id, other):
        assert _report(client, visit).status_code == 200
    assert _pay(client, job_id, FEE).status_code == 201
    payment = client.get(f"/v1/jobs/{job_id}/payments").json()[0]["id"]

    assert client.delete(f"/v1/jobs/{other}/payments/{payment}").status_code == 404
    assert client.delete(f"/v1/jobs/{job_id}/payments/{uuid4()}").status_code == 404
    assert client.delete(f"/v1/jobs/{job_id}/payments/{payment}").status_code == 204
    assert client.delete(f"/v1/jobs/{job_id}/payments/{payment}").status_code == 404

    assert client.get(f"/v1/jobs/{job_id}").json()["paid_kurus"] == 0
    assert client.get(f"/v1/jobs/{job_id}/payments").json() == []
    kinds = [e["kind"] for e in client.get(f"/v1/jobs/{job_id}/events").json()]
    assert kinds[-2:] == ["paid", "payment_removed"]
    # With the money given back, the visit can be called off after all.
    cancel = client.post(f"/v1/jobs/{job_id}/transition", json={"to": "cancelled"})
    assert cancel.status_code == 200


def test_the_office_sees_who_owes_and_what_came_in(client: TestClient) -> None:
    _technician(client)
    owing = _charged(client, _job(client, title="Owing", customer_name="Zeynep"))
    paid = _charged(client, _job(client, title="Paid", customer_name="Ali"))
    _job(client, title="Waiting")
    assert _pay(client, owing, 25_000).status_code == 201
    assert (
        _pay(client, paid, FEE, received_on=(TODAY - timedelta(days=40)).isoformat()).status_code
        == 201
    )

    unpaid = client.get("/v1/jobs", params={"unpaid": True}).json()
    assert [(j["title"], j["paid_kurus"]) for j in unpaid] == [("Owing", 25_000)]

    recent = client.get("/v1/payments").json()
    assert [(p["job_title"], p["customer_name"], p["amount_kurus"]) for p in recent] == [
        ("Owing", "Zeynep", 25_000)
    ]
    since = (TODAY - timedelta(days=40)).isoformat()
    both = client.get("/v1/payments", params={"since": since}).json()
    assert [p["job_title"] for p in both] == ["Owing", "Paid"]
    first_page = client.get("/v1/payments", params={"since": since, "limit": 1})
    cursor = first_page.headers["X-Next-Cursor"]
    second_page = client.get("/v1/payments", params={"since": since, "limit": 1, "cursor": cursor})
    assert [p["job_title"] for p in first_page.json() + second_page.json()] == ["Owing", "Paid"]


def test_a_technician_collects_only_their_own_visit_and_cannot_backdate_or_remove(
    client: TestClient, browser: TestClient
) -> None:
    ada = _technician(client)
    mine = _charged(client)
    login = {"email": "ada@pilot.test", "password": PASSWORD}
    assert client.put(f"/v1/technicians/{ada}/login", json=login).status_code == 200
    bob = _technician(client, "bob")
    theirs = _job(client)
    client.post(
        f"/v1/jobs/{theirs}/assign",
        json={"technician_id": bob, "scheduled_start": "2099-01-05T09:00:00+03:00"},
    )
    assert browser.post("/v1/auth/login", json=login).status_code == 200

    week_ago = (TODAY - timedelta(days=7)).isoformat()
    taken = _pay(browser, mine, 1_000, received_on=week_ago)
    assert taken.status_code == 201
    [payment] = browser.get(f"/v1/jobs/{mine}/payments").json()
    assert (payment["received_on"], payment["recorded_by"]) == (TODAY.isoformat(), login["email"])

    for job_id in (theirs, str(uuid4())):
        assert _pay(browser, job_id, 100).status_code == 404
        assert browser.get(f"/v1/jobs/{job_id}/payments").status_code == 404
    assert browser.delete(f"/v1/jobs/{mine}/payments/{payment['id']}").status_code == 403
    assert browser.get("/v1/payments").status_code == 403


def test_nobody_touches_money_without_signing_in(client: TestClient, browser: TestClient) -> None:
    _technician(client)
    job_id = _charged(client)
    assert _pay(browser, job_id, 100).status_code == 401
    assert browser.get(f"/v1/jobs/{job_id}/payments").status_code == 401
    assert browser.delete(f"/v1/jobs/{job_id}/payments/{uuid4()}").status_code == 401
    assert browser.get("/v1/payments").status_code == 401
