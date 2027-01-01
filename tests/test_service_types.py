"""The firm's service types (picking one fills in a new job), the sets to start from,
and the price the customer was told, which stays with the job."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.api.schemas import ServiceTypeWrite
from dispatch_engine.starter_sets import STARTER_SETS

PASSWORD = "correct horse battery"
SERVICE = {"name": "Kombi bakımı", "skill": "kombi", "duration_min": 45, "fee_kurus": 120_000}


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _technician(client: TestClient, browser: TestClient, *skills: str) -> str:
    """Ada, signed in on `browser`."""
    body = {"name": "ada", "max_jobs": 5, "skills": list(skills)}
    ada = str(client.post("/v1/technicians", json=body).json()["id"])
    login = {"email": "ada@pilot.test", "password": PASSWORD}
    assert client.put(f"/v1/technicians/{ada}/login", json=login).status_code == 200
    assert browser.post("/v1/auth/login", json=login).status_code == 200
    return ada


def _add(client: TestClient, **changes: Any) -> Any:
    return client.post("/v1/service-types", json=SERVICE | changes)


def _listed(client: TestClient) -> list[dict[str, Any]]:
    listed: list[dict[str, Any]] = client.get("/v1/service-types").json()
    return listed


def test_a_service_type_is_added_changed_and_removed(client: TestClient) -> None:
    created = _add(client)
    assert created.status_code == 201
    url = f"/v1/service-types/{created.json()['id']}"
    assert _listed(client) == [SERVICE | {"id": created.json()["id"]}]

    priced_on_site = SERVICE | {"duration_min": 60, "fee_kurus": None}
    changed = client.put(url, json=priced_on_site)
    assert (changed.status_code, _listed(client)) == (200, [changed.json()])
    assert changed.json() == priced_on_site | {"id": created.json()["id"]}

    assert client.delete(url).status_code == 204
    assert _listed(client) == []
    assert client.put(url, json=SERVICE).status_code == 404
    assert client.delete(url).status_code == 404


def test_types_are_listed_by_name_page_by_page(client: TestClient) -> None:
    for name in ("Şofben tamiri", "Su kaçağı", "Çatı izolasyonu", "Cam balkon"):
        assert _add(client, name=name).status_code == 201
    first = client.get("/v1/service-types", params={"limit": 3})
    rest = client.get(
        "/v1/service-types", params={"limit": 3, "cursor": first.headers["X-Next-Cursor"]}
    )
    names = [s["name"] for s in first.json() + rest.json()]
    assert names == ["Cam balkon", "Çatı izolasyonu", "Su kaçağı", "Şofben tamiri"]


def test_two_types_cannot_share_a_name(client: TestClient) -> None:
    kept = _add(client).json()
    again = _add(client, name="KOMBİ  BAKIMI", fee_kurus=1)
    assert (again.status_code, again.json()["code"]) == (409, "service_type_exists")

    other = _add(client, name="Kombi arızası").json()
    clash = client.put(f"/v1/service-types/{other['id']}", json=SERVICE)
    assert (clash.status_code, clash.json()["code"]) == (409, "service_type_exists")

    # Writing its own name differently is not a clash, and a removed one's is free again.
    url = f"/v1/service-types/{kept['id']}"
    assert client.put(url, json=SERVICE | {"name": "Kombi Bakımı"}).status_code == 200
    assert client.delete(url).status_code == 204
    assert _add(client).status_code == 201


@pytest.mark.parametrize(
    "bad",
    [
        {"name": ""},
        {"name": "   "},
        {"skill": "  "},
        {"duration_min": 0},
        {"duration_min": 481},
        {"fee_kurus": -1},
        {"name": "a\x00b"},
    ],
    ids=str,
)
def test_what_a_type_cannot_hold(client: TestClient, bad: dict[str, Any]) -> None:
    assert _add(client, **bad).status_code == 422
    assert _listed(client) == []


def test_service_types_are_the_offices(client: TestClient, browser: TestClient) -> None:
    url = f"/v1/service-types/{_add(client).json()['id']}"
    everything = [
        ("GET", "/v1/service-types"),
        ("POST", "/v1/service-types"),
        ("PUT", url),
        ("DELETE", url),
        ("GET", "/v1/service-types/starter-sets"),
        ("POST", "/v1/service-types/starter-sets/kombi-klima"),
    ]
    for method, path in everything:
        assert browser.request(method, path, json=SERVICE).status_code == 401, path
    _technician(client, browser, "kombi")
    for method, path in everything:
        assert browser.request(method, path, json=SERVICE).status_code == 403, path
    assert len(_listed(client)) == 1


def test_a_starter_set_is_added_once_and_leaves_what_is_there(client: TestClient) -> None:
    offered = client.get("/v1/service-types/starter-sets").json()
    assert [s["key"] for s in offered] == list(STARTER_SETS)
    boilers = next(s for s in offered if s["key"] == "kombi-klima")
    taken = boilers["services"][0]
    mine = _add(client, name=taken.upper(), skill="KOMBİ", fee_kurus=99_000).json()

    url = "/v1/service-types/starter-sets/kombi-klima"
    added = client.post(url)
    assert added.status_code == 201
    assert len(added.json()) == len(boilers["services"]) - 1
    listed = _listed(client)
    assert len(listed) == len(boilers["services"])
    assert mine in listed  # the firm's own price was not overwritten
    # The set says "kombi", this firm already writes "KOMBİ": one skill, one spelling.
    assert "kombi" not in {s["skill"] for s in listed}

    assert client.post(url).json() == []
    assert len(_listed(client)) == len(boilers["services"])
    assert client.post("/v1/service-types/starter-sets/uzay").status_code == 404


def test_every_starter_set_can_be_used_as_it_is() -> None:
    assert list(STARTER_SETS) == ["kombi-klima", "su-aritma", "asansor"]
    for key, offered in STARTER_SETS.items():
        names = [s.name for s in offered.services]
        assert len(set(names)) == len(names) >= 3, key
        for service in offered.services:
            ServiceTypeWrite(
                name=service.name, skill=service.skill, duration_min=service.duration_min
            )
            assert service.fee_kurus is None, "a price is the firm's to set"


def test_the_price_told_on_the_phone_stays_with_the_job(
    client: TestClient, browser: TestClient
) -> None:
    ada = _technician(client, browser, "kombi")
    service = _add(client).json()
    body = {"title": service["name"], "skill": "kombi", "quoted_fee_kurus": service["fee_kurus"]}
    job = client.post("/v1/jobs", json=body).json()
    assert job["quoted_fee_kurus"] == 120_000
    # The list price goes up; what this customer heard does not.
    client.put(f"/v1/service-types/{service['id']}", json=SERVICE | {"fee_kurus": 150_000})
    client.post(f"/v1/jobs/{job['id']}/dispatch")

    mine = browser.get("/v1/me/jobs").json()
    assert (mine[0]["technician_id"], mine[0]["quoted_fee_kurus"]) == (ada, 120_000)
    # It is a promise, not a debt: nothing to collect until the visit's own fee is written.
    for step in ("en_route", "on_site"):
        browser.post(f"/v1/jobs/{job['id']}/transition", json={"to": step})
    assert client.get("/v1/jobs", params={"unpaid": True}).json() == []
    report = {"work_done": "Cleaned", "fee_kurus": 130_000}
    filed = browser.put(f"/v1/jobs/{job['id']}/report", json=report).json()
    assert (filed["quoted_fee_kurus"], filed["report"]["fee_kurus"]) == (120_000, 130_000)


def test_a_corrected_quote_is_an_edit_like_any_other(client: TestClient) -> None:
    body = {"title": "Bakım", "skill": "kombi", "quoted_fee_kurus": 90_000}
    job = client.post("/v1/jobs", json=body).json()
    url = f"/v1/jobs/{job['id']}"
    assert client.put(url, json=body | {"quoted_fee_kurus": 95_000}).status_code == 200
    assert client.get(url).json()["quoted_fee_kurus"] == 95_000
    assert [e["kind"] for e in client.get(f"{url}/events").json()] == ["created", "edited"]
    assert client.put(url, json=body | {"quoted_fee_kurus": -1}).status_code == 422
    assert client.put(url, json={"title": "Bakım", "skill": "kombi"}).status_code == 200
    assert client.get(url).json()["quoted_fee_kurus"] is None
