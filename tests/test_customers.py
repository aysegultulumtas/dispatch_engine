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
    counts = {"jobs": 0, "unfinished": 0, "devices": 0}
    assert client.get("/v1/customers").json() == [{**customer, **counts}]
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


def _names(client: TestClient, **params: str | int) -> list[str]:
    r = client.get("/v1/customers", params=params)
    assert r.status_code == 200, r.text
    return [c["name"] for c in r.json()]


def test_customers_come_in_turkish_alphabetical_order_page_by_page(client: TestClient) -> None:
    for name in ("Zeynep", "Çiğdem", "Cem", "İpek", "Işıl", "Şule", "Selin", "Cem"):
        _customer(client, name=name)
    ordered = ["Cem", "Cem", "Çiğdem", "Işıl", "İpek", "Selin", "Şule", "Zeynep"]
    assert _names(client) == ordered

    seen: list[dict[str, Any]] = []
    params: dict[str, str | int] = {"limit": 1}
    for _ in ordered:
        page = client.get("/v1/customers", params=params)
        seen += page.json()
        params["cursor"] = page.headers.get("X-Next-Cursor", "")
    assert [c["name"] for c in seen] == ordered
    assert len({c["id"] for c in seen}) == len(ordered)  # both Cems, once each
    assert params["cursor"] == ""  # nothing after the last one


def test_a_customer_is_found_however_they_are_typed(client: TestClient) -> None:
    _customer(client, name="Çiğdem IŞIK", phone="+90 532 111 22 33", address="Gül Sk. No:5")
    _customer(client, name="Cem Kaya", phone=None, address="Çankaya Cd. No:7")

    for q in (
        "cigdem",
        "ÇİĞDEM",
        "ışık",
        "isik çiğ",
        "gul sk",
        "0532 111",
        "(532) 1112233",
        "No:5",
    ):
        assert _names(client, q=q) == ["Çiğdem IŞIK"], q
    assert _names(client, q="  kaya ") == ["Cem Kaya"]
    for q in ("   ", "%", "_"):  # nothing to look for
        assert _names(client, q=q) == ["Cem Kaya", "Çiğdem IŞIK"], q
    for q in ("999", "kaya 5", "a" * 100):
        assert _names(client, q=q) == [], q
    assert client.get("/v1/customers", params={"q": "a" * 101}).status_code == 422
    assert client.get("/v1/customers", params={"q": "a\x00"}).status_code == 422


def test_a_surname_is_not_found_inside_a_district(client: TestClient) -> None:
    """Half of Ankara lives in Çankaya: "kaya" has to mean the family."""
    _customer(client, name="Zeynep Kaya", address="Moda Cd. No:1")
    _customer(client, name="Zeynep Arslan", address="Gül Sk. No:2, Çankaya")
    assert _names(client, q="zeynep kaya") == ["Zeynep Kaya"]
    assert _names(client, q="zey çanka") == ["Zeynep Arslan"]


def test_the_list_says_what_each_customer_has(client: TestClient) -> None:
    customer = _customer(client)
    quiet = _customer(client, name="Zeynep")
    _job(client, customer)
    closed = _job(client, customer)
    client.post(f"/v1/jobs/{closed['id']}/transition", json={"to": "cancelled"})
    device = {"customer_id": customer["id"], "name": "Boiler", "skill": "hvac"}
    client.post("/v1/devices", json=device)

    listed = {c["id"]: c for c in client.get("/v1/customers").json()}
    counts = [
        tuple(listed[c["id"]][k] for k in ("jobs", "unfinished", "devices"))
        for c in (customer, quiet)
    ]
    assert counts == [(2, 1, 1), (0, 0, 0)]


def test_a_callers_last_visits_come_newest_first(client: TestClient) -> None:
    """What the office reads while the customer is still on the line."""
    customer, other = _customer(client), _customer(client, name="Zeynep")

    def visit(day: int, who: dict[str, Any]) -> str:
        hours = {
            "window_start": f"2027-03-{day:02}T09:00:00+03:00",
            "window_end": f"2027-03-{day:02}T12:00:00+03:00",
        }
        return str(_job(client, who, **hours)["id"])

    by_day = {day: visit(day, customer) for day in (4, 2, 5, 3)}  # not entered in order
    visit(6, other)

    params: dict[str, Any] = {"customer_id": customer["id"], "latest": True, "limit": 3}
    page = client.get("/v1/jobs", params=params)
    assert [j["id"] for j in page.json()] == [by_day[5], by_day[4], by_day[3]]
    params["cursor"] = page.headers["X-Next-Cursor"]
    rest = client.get("/v1/jobs", params=params)
    assert [j["id"] for j in rest.json()] == [by_day[2]]
    assert "X-Next-Cursor" not in rest.headers
