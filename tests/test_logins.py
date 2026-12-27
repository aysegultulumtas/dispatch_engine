"""Staff give technicians their sign-ins; people change their own password."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.infra.accounts import Account, InMemoryAccountStore, Role, hash_password

PASSWORD = "correct horse battery"
NEW_PASSWORD = "staple battery horse"


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _technician(client: TestClient, name: str = "ada") -> str:
    r = client.post("/v1/technicians", json={"name": name, "max_jobs": 3, "skills": ["hvac"]})
    return str(r.json()["id"])


def _give_login(
    client: TestClient, technician_id: str, email: str, password: str = PASSWORD
) -> int:
    body = {"email": email, "password": password}
    return client.put(f"/v1/technicians/{technician_id}/login", json=body).status_code


def _sign_in(c: TestClient, email: str, password: str = PASSWORD) -> int:
    return c.post("/v1/auth/login", json={"email": email, "password": password}).status_code


def _change(c: TestClient, current: str = PASSWORD, new: str = NEW_PASSWORD) -> int:
    body = {"current_password": current, "new_password": new}
    return c.post("/v1/auth/password", json=body).status_code


def test_a_new_technician_can_sign_in_once_given_a_login(
    client: TestClient, browser: TestClient
) -> None:
    ada = _technician(client)
    assert client.get(f"/v1/technicians/{ada}/login").json() == {"email": None}

    assert _give_login(client, ada, "Ada@Pilot.test") == 200
    assert client.get(f"/v1/technicians/{ada}/login").json() == {"email": "ada@pilot.test"}
    assert _sign_in(browser, "ada@pilot.test") == 200
    me = browser.get("/v1/auth/me").json()
    assert (me["role"], me["technician_id"], me["name"]) == ("technician", ada, "ada")


def test_a_reset_password_ends_the_technicians_sessions(
    client: TestClient, browser: TestClient
) -> None:
    ada = _technician(client)
    _give_login(client, ada, "ada@pilot.test")
    assert _sign_in(browser, "ada@pilot.test") == 200

    assert _give_login(client, ada, "ada@pilot.test", NEW_PASSWORD) == 200

    assert browser.get("/v1/auth/me").status_code == 401
    assert _sign_in(browser, "ada@pilot.test") == 401
    assert _sign_in(browser, "ada@pilot.test", NEW_PASSWORD) == 200


def test_an_address_belongs_to_one_person_until_they_are_removed(client: TestClient) -> None:
    ada, bob = _technician(client), _technician(client, "bob")
    _give_login(client, ada, "team@pilot.test")
    assert _give_login(client, bob, "team@pilot.test") == 409

    assert client.delete(f"/v1/technicians/{ada}").status_code == 204
    assert _give_login(client, bob, "team@pilot.test") == 200


def test_login_setup_is_validated(client: TestClient) -> None:
    ada = _technician(client)
    assert _give_login(client, ada, "not-an-address") == 422
    assert _give_login(client, ada, "ada@pilot.test", "short") == 422
    assert _give_login(client, str(uuid4()), "ada@pilot.test") == 404


def test_the_demos_published_sign_ins_cannot_be_changed(
    client: TestClient, browser: TestClient, accounts: InMemoryAccountStore
) -> None:
    import asyncio

    ada = _technician(client)
    assert _give_login(client, ada, "ada@example.com") == 409

    asyncio.run(
        accounts.add(
            Account(email="dispatcher@example.com", name="Demo", role=Role.DISPATCHER),
            hash_password(PASSWORD),
        )
    )
    assert _sign_in(browser, "dispatcher@example.com") == 200
    assert _change(browser) == 409


def test_changing_your_password(client: TestClient, app: FastAPI, browser: TestClient) -> None:
    ada = _technician(client)
    _give_login(client, ada, "ada@pilot.test")
    assert _sign_in(browser, "ada@pilot.test") == 200
    with TestClient(app, base_url="https://testserver") as other_device:
        assert _sign_in(other_device, "ada@pilot.test") == 200

        assert _change(browser, current="wrong password here") == 403
        assert _change(browser, new="short") == 422
        assert _change(browser) == 204

        assert browser.get("/v1/auth/me").status_code == 200  # this one stays signed in
        assert other_device.get("/v1/auth/me").status_code == 401
    assert _sign_in(browser, "ada@pilot.test") == 401
    assert _sign_in(browser, "ada@pilot.test", NEW_PASSWORD) == 200


def test_who_may_do_what(client: TestClient, browser: TestClient) -> None:
    ada, bob = _technician(client), _technician(client, "bob")
    _give_login(client, ada, "ada@pilot.test")
    assert _sign_in(browser, "ada@pilot.test") == 200
    # A technician cannot hand out sign-ins; the machine key has no password of its own.
    assert _give_login(browser, bob, "bob@pilot.test") == 403
    assert _change(client) == 400
