"""People sign in with a session cookie; what each role may do."""

from collections.abc import Iterator
from datetime import datetime, time, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.domain import OPERATING_TZ
from dispatch_engine.infra.accounts import Account, InMemoryAccountStore, Role, hash_password

PASSWORD = "correct horse battery"


def _tomorrow(hour: int) -> str:
    day = datetime.now(OPERATING_TZ).date() + timedelta(days=1)
    return datetime.combine(day, time(hour), OPERATING_TZ).isoformat()


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def crew(client: TestClient, accounts: InMemoryAccountStore) -> dict[str, str]:
    """Two technicians with one booked job each, and their sign-ins."""
    ids: dict[str, str] = {}
    for name in ("ada", "bob"):
        tech = client.post(
            "/v1/technicians", json={"name": name, "max_jobs": 3, "skills": ["hvac"]}
        ).json()
        job = client.post("/v1/jobs", json={"title": f"{name}'s job", "skill": "hvac"}).json()
        client.post(
            f"/v1/jobs/{job['id']}/assign",
            json={"technician_id": tech["id"], "scheduled_start": _tomorrow(9)},
        )
        ids[f"{name}_tech"], ids[f"{name}_job"] = tech["id"], job["id"]
    return ids


async def _account(store: InMemoryAccountStore, email: str, role: Role, tech: str | None) -> None:
    from uuid import UUID

    account = Account(
        email=email, name=email, role=role, technician_id=UUID(tech) if tech else None
    )
    await store.add(account, hash_password(PASSWORD))


def _sign_in(c: TestClient, email: str, password: str = PASSWORD) -> int:
    return c.post("/v1/auth/login", json={"email": email, "password": password}).status_code


@pytest.fixture
def signed_in_as(
    browser: TestClient, accounts: InMemoryAccountStore, crew: dict[str, str]
) -> object:
    import asyncio

    def sign_in(who: str) -> TestClient:
        role = Role.DISPATCHER if who == "dispatcher" else Role.TECHNICIAN
        tech = crew.get(f"{who}_tech")
        asyncio.run(_account(accounts, f"{who}@example.com", role, tech))
        assert _sign_in(browser, f"{who}@example.com") == 200
        return browser

    return sign_in


def test_sign_in_sets_a_locked_down_cookie(
    browser: TestClient, accounts: InMemoryAccountStore
) -> None:
    import asyncio

    asyncio.run(_account(accounts, "Disp@Example.com", Role.DISPATCHER, None))
    r = browser.post("/v1/auth/login", json={"email": "disp@example.com", "password": PASSWORD})
    assert r.status_code == 200
    assert r.json()["role"] == "dispatcher"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-dispatch_session=")
    for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=43200"):
        assert attribute in cookie
    assert browser.get("/v1/auth/me").json()["email"] == "disp@example.com"


def test_wrong_password_and_unknown_email_look_the_same(
    browser: TestClient, accounts: InMemoryAccountStore
) -> None:
    import asyncio

    asyncio.run(_account(accounts, "a@example.com", Role.DISPATCHER, None))
    wrong = browser.post("/v1/auth/login", json={"email": "a@example.com", "password": "nope"})
    unknown = browser.post("/v1/auth/login", json={"email": "z@example.com", "password": "nope"})
    assert (wrong.status_code, unknown.status_code) == (401, 401)
    assert wrong.json() == unknown.json()
    assert browser.get("/v1/jobs").status_code == 401


def test_inactive_account_cannot_sign_in(
    browser: TestClient, accounts: InMemoryAccountStore
) -> None:
    import asyncio

    account = Account(email="gone@example.com", name="Gone", role=Role.DISPATCHER, active=False)
    asyncio.run(accounts.add(account, hash_password(PASSWORD)))
    assert _sign_in(browser, "gone@example.com") == 401


def test_dispatcher_sees_everything(signed_in_as, crew: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    c = signed_in_as("dispatcher")
    assert len(c.get("/v1/jobs").json()) == 2
    assert c.get("/v1/technicians").status_code == 200
    assert c.get("/v1/me/jobs").status_code == 403  # no technician behind this account


def test_technician_sees_and_moves_only_their_own_jobs(signed_in_as, crew: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    c = signed_in_as("ada")
    mine, theirs = crew["ada_job"], crew["bob_job"]
    assert [j["id"] for j in c.get("/v1/me/jobs").json()] == [mine]
    assert c.get(f"/v1/jobs/{mine}").status_code == 200
    assert c.get(f"/v1/jobs/{theirs}").status_code == 404  # not 403: existence does not leak
    assert c.get(f"/v1/jobs/{theirs}/events").status_code == 404
    assert c.post(f"/v1/jobs/{theirs}/transition", json={"to": "en_route"}).status_code == 404

    for status in ("en_route", "on_site", "completed"):
        r = c.post(f"/v1/jobs/{mine}/transition", json={"to": status})
        assert r.status_code == 200 and r.json()["status"] == status


def test_technician_cannot_do_dispatcher_work(signed_in_as, crew: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    c = signed_in_as("ada")
    assert c.get("/v1/jobs").status_code == 403
    assert c.get("/v1/technicians").status_code == 403
    assert c.post("/v1/dispatch-runs").status_code == 403
    assert c.post(f"/v1/jobs/{crew['ada_job']}/unassign").status_code == 403
    assert (
        c.post(f"/v1/jobs/{crew['ada_job']}/transition", json={"to": "cancelled"}).status_code
        == 403
    )


def test_cross_site_writes_with_the_cookie_are_refused(signed_in_as, crew: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    c = signed_in_as("ada")
    url = f"/v1/jobs/{crew['ada_job']}/transition"
    assert (
        c.post(url, json={"to": "en_route"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code
        == 403
    )
    assert (
        c.post(url, json={"to": "en_route"}, headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        c.post(url, json={"to": "en_route"}, headers={"Sec-Fetch-Site": "same-origin"}).status_code
        == 200
    )
    assert c.get(url.rsplit("/", 1)[0], headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200
    # An older browser (no Fetch Metadata) on the deployed site itself: its own host.
    assert (
        c.post(url, json={"to": "on_site"}, headers={"Origin": "https://testserver"}).status_code
        == 200
    )


def test_sign_in_from_another_site_is_refused(browser: TestClient) -> None:
    r = browser.post(
        "/v1/auth/login",
        json={"email": "a@example.com", "password": "x"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403


def test_sign_out_ends_the_session(signed_in_as) -> None:  # type: ignore[no-untyped-def]
    c = signed_in_as("dispatcher")
    stolen = c.cookies.get("__Host-dispatch_session")
    assert c.post("/v1/auth/logout").status_code == 204
    assert c.get("/v1/auth/me").status_code == 401
    c.cookies.set("__Host-dispatch_session", stolen)  # a copied cookie is dead too
    assert c.get("/v1/auth/me").status_code == 401


def test_api_key_is_a_full_access_machine_caller(client: TestClient) -> None:
    me = client.get("/v1/auth/me").json()
    assert (me["role"], me["name"], me["id"]) == ("admin", "API key", None)


def test_technician_adds_a_note_to_their_own_job(signed_in_as, crew: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    c = signed_in_as("ada")
    r = c.post(f"/v1/jobs/{crew['ada_job']}/notes", json={"text": "  Needs a 15 mm valve  "})
    assert r.status_code == 201
    assert (r.json()["kind"], r.json()["note"]) == ("note_added", "Needs a 15 mm valve")
    events = c.get(f"/v1/jobs/{crew['ada_job']}/events").json()
    assert events[-1]["note"] == "Needs a 15 mm valve"
    assert c.post(f"/v1/jobs/{crew['bob_job']}/notes", json={"text": "x"}).status_code == 404
    assert c.post(f"/v1/jobs/{crew['ada_job']}/notes", json={"text": "   "}).status_code == 422
    assert c.post(f"/v1/jobs/{crew['ada_job']}/notes", json={"text": "x" * 1001}).status_code == 422


def test_a_completed_job_stays_on_the_technicians_list(signed_in_as, crew: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    c = signed_in_as("ada")
    for status in ("en_route", "on_site", "completed"):
        c.post(f"/v1/jobs/{crew['ada_job']}/transition", json={"to": status})
    listed = c.get("/v1/me/jobs").json()
    assert [(j["id"], j["status"]) for j in listed] == [(crew["ada_job"], "completed")]


def test_only_admins_may_reset_the_demo(signed_in_as) -> None:  # type: ignore[no-untyped-def]
    for who in ("dispatcher", "ada"):
        r = signed_in_as(who).post("/v1/admin/demo/reset")
        assert (r.status_code, r.json()["detail"]) == (403, "admin access only")
