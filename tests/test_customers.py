"""Customer records. A job copies the customer's details when it is booked; a
corrected name or phone follows the work still ahead, history keeps its copy."""

from typing import Any

from fastapi.testclient import TestClient

DENIZ = {"name": "Deniz Uçar", "phone": "+90 000 500 00 01", "address": "Moda Cd. No:1"}


def _customer(client: TestClient, **changes: Any) -> dict[str, Any]:
    r = client.post("/v1/customers", json={**DENIZ, **changes})
    assert r.status_code == 201, r.text
    return dict(r.json())


def _job(client: TestClient, customer: dict[str, Any], **changes: Any) -> dict[str, Any]:
    body = {
        "title": "Boiler service",
        "skill": "hvac",
        "customer_id": customer["id"],
        "customer_name": customer["name"],
        "customer_phone": customer["phone"],
        **changes,
    }
    r = client.post("/v1/jobs", json=body)
    assert r.status_code == 201, r.text
    return dict(r.json())


def test_customers_can_be_added_listed_and_edited(client: TestClient) -> None:
    customer = _customer(client)
    assert client.get("/v1/customers").json() == [customer]
    body = {**DENIZ, "notes": "Dog in the garden"}
    r = client.put(f"/v1/customers/{customer['id']}", json=body)
    assert r.status_code == 200
    assert r.json()["notes"] == "Dog in the garden"


def test_a_job_keeps_the_link_to_its_customer(client: TestClient) -> None:
    customer = _customer(client)
    job = _job(client, customer)
    assert client.get(f"/v1/jobs/{job['id']}").json()["customer_id"] == customer["id"]


def test_a_job_cannot_point_at_a_customer_that_does_not_exist(client: TestClient) -> None:
    ghost = {"id": "00000000-0000-0000-0000-000000000000", "name": "x", "phone": "1"}
    r = client.post("/v1/jobs", json={"title": "t", "skill": "hvac", "customer_id": ghost["id"]})
    assert r.status_code == 404
    assert client.get("/v1/jobs").json() == []


def test_a_corrected_phone_reaches_the_work_still_ahead(client: TestClient) -> None:
    customer = _customer(client)
    waiting = _job(client, customer)
    own_contact = _job(client, customer, customer_phone="+90 000 599 99 99")  # a tenant
    closed = _job(client, customer)
    client.post(f"/v1/jobs/{closed['id']}/transition", json={"to": "cancelled"})

    new_phone = "+90 000 500 00 02"
    client.put(f"/v1/customers/{customer['id']}", json={**DENIZ, "phone": new_phone})

    phone = {j["id"]: j["customer_phone"] for j in client.get("/v1/jobs").json()}
    assert phone[waiting["id"]] == new_phone
    assert phone[own_contact["id"]] == "+90 000 599 99 99"
    assert phone[closed["id"]] == DENIZ["phone"]
    assert [e["kind"] for e in client.get(f"/v1/jobs/{waiting['id']}/events").json()] == [
        "created",
        "edited",
    ]


def test_a_customer_with_unfinished_work_cannot_be_removed(client: TestClient) -> None:
    customer = _customer(client)
    job = _job(client, customer)
    r = client.delete(f"/v1/customers/{customer['id']}")
    assert (r.status_code, r.json()["code"]) == (409, "customer_has_open_jobs")

    client.post(f"/v1/jobs/{job['id']}/transition", json={"to": "cancelled"})
    assert client.delete(f"/v1/customers/{customer['id']}").status_code == 204
    assert client.get("/v1/customers").json() == []
    assert client.get(f"/v1/jobs/{job['id']}").json()["customer_name"] == DENIZ["name"]


def test_an_unknown_customer_is_a_404(client: TestClient) -> None:
    ghost = "00000000-0000-0000-0000-000000000000"
    assert client.put(f"/v1/customers/{ghost}", json=DENIZ).status_code == 404
    assert client.delete(f"/v1/customers/{ghost}").status_code == 404
