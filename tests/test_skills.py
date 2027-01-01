"""One skill, one spelling. A job is matched to technicians by exact text, so "Kombi"
on the technician and "KOMBİ" on the job used to mean that nobody could take it."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from dispatch_engine.domain import Spellings

from .test_import import upload


def _technician(client: TestClient, name: str, *skills: str) -> dict[str, Any]:
    body = {"name": name, "max_jobs": 5, "skills": list(skills)}
    created = client.post("/v1/technicians", json=body)
    assert created.status_code == 201, created.text
    technician: dict[str, Any] = created.json()
    return technician


def _job(client: TestClient, skill: str) -> dict[str, Any]:
    created = client.post("/v1/jobs", json={"title": "No hot water", "skill": skill})
    assert created.status_code == 201, created.text
    job: dict[str, Any] = created.json()
    return job


def test_a_skill_keeps_its_first_spelling() -> None:
    spellings = Spellings(["Kombi", "su arıtma", "KOMBİ"])
    assert [spellings.spell(s) for s in ("kombi", " KOMBİ ", "Su  Aritma", "SU ARITMA")] == [
        "Kombi",
        "Kombi",
        "su arıtma",
        "su arıtma",
    ]
    assert spellings.spell(" asansör  bakımı ") == "asansör bakımı"  # new: tidied, kept
    assert spellings.spell("Asansör Bakımı") == "asansör bakımı"
    # Nothing but punctuation: still itself, and not everything else like it.
    assert (spellings.spell("+"), spellings.spell("-")) == ("+", "-")


def test_a_job_finds_its_technician_however_the_skill_was_typed(client: TestClient) -> None:
    ada = _technician(client, "ada", "Kombi")
    job = _job(client, " KOMBİ ")
    assert job["skill"] == "Kombi"
    assert client.post(f"/v1/jobs/{job['id']}/dispatch").json()["technician_id"] == ada["id"]

    body = {"title": "No hot water", "skill": "kombi"}
    assert client.put(f"/v1/jobs/{job['id']}", json=body).json()["skill"] == "Kombi"


def test_a_new_technician_takes_the_spelling_of_the_work_waiting(client: TestClient) -> None:
    """The other way round: the job came first, and is not rewritten behind anybody's back."""
    job = _job(client, "asansör")
    ada = _technician(client, "ada", "ASANSÖR", "Asansör", "klima")
    assert ada["skills"] == ["asansör", "klima"]
    assert client.post(f"/v1/jobs/{job['id']}/dispatch").json()["technician_id"] == ada["id"]


def test_every_record_takes_the_spelling_in_use(client: TestClient) -> None:
    ada = _technician(client, "ada", "Kombi")
    owner = client.post("/v1/customers", json={"name": "Ayşe"}).json()["id"]
    device = {"customer_id": owner, "name": "Baymak", "skill": "KOMBİ"}
    service = {"name": "Kombi bakımı", "skill": "kombi"}
    made = [client.post("/v1/devices", json=device), client.post("/v1/service-types", json=service)]
    assert [r.json()["skill"] for r in made] == ["Kombi", "Kombi"]

    urls = [f"/v1/devices/{made[0].json()['id']}", f"/v1/service-types/{made[1].json()['id']}"]
    changed = [client.put(urls[0], json=device), client.put(urls[1], json=service)]
    assert [r.json()["skill"] for r in changed] == ["Kombi", "Kombi"]

    team = {"name": "ada", "max_jobs": 5, "skills": ["KOMBİ", "Klima"]}
    revised = client.put(f"/v1/technicians/{ada['id']}", json=team).json()
    assert revised["skills"] == ["Klima", "Kombi"]


def test_a_file_takes_the_spelling_of_service_types_and_devices_too(client: TestClient) -> None:
    """Technicians used to be compared with each other only."""
    client.post("/v1/service-types", json={"name": "Petek temizliği", "skill": "petek"})
    owner = client.post("/v1/customers", json={"name": "Ali Kaya"}).json()["id"]
    client.post("/v1/devices", json={"customer_id": owner, "name": "Filtre", "skill": "su arıtma"})

    text = 'Ad,Beceriler\nHakan,"PETEK, Su Arıtma"\n'
    assert upload(client, "technicians", text, encoding="utf-8-sig").json()["added"] == 1
    assert client.get("/v1/technicians").json()[0]["skills"] == ["petek", "su arıtma"]

    text = "Müşteri;Cihaz;Tür\nAli Kaya;Kombi 24;Petek\n"
    added = upload(client, "devices", text).json()
    assert (added["added"], added["unknown_skills"]) == (1, [])
    assert {d["skill"] for d in client.get("/v1/devices").json()} == {"petek", "su arıtma"}


@pytest.mark.parametrize("skill", ["", "   ", "\t"])
def test_a_blank_skill_is_no_skill(client: TestClient, skill: str) -> None:
    body = {"title": "x", "skill": skill}
    assert client.post("/v1/jobs", json=body).status_code == 422
    team = {"name": "ada", "max_jobs": 5, "skills": ["kombi", skill]}
    assert client.post("/v1/technicians", json=team).status_code == 422
