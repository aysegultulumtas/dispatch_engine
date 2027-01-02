"""A visit that ends with the work not done: why is kept, and a follow-up carries the
work on. Nothing may take such a visit for a finished job."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.domain import (
    OPERATING_TZ,
    DispatchEngine,
    Job,
    JobStatus,
    Technician,
    UnplacedReason,
    explain_unplaced,
    local_day,
)

PASSWORD = "correct horse battery"
TODAY = local_day(datetime.now(UTC))
PART = "Fan motor, Baymak 24 kW"
GATE = "Gate code 4512"
HOURS = {"window_start": "2099-01-05T09:00:00+03:00", "window_end": "2099-01-05T12:00:00+03:00"}


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _technician(client: TestClient, name: str = "ada") -> str:
    body = {"name": name, "max_jobs": 5, "skills": ["hvac"]}
    return str(client.post("/v1/technicians", json=body).json()["id"])


def _sign_in(client: TestClient, browser: TestClient, technician_id: str, name: str) -> None:
    login = {"email": f"{name}@pilot.test", "password": PASSWORD}
    assert client.put(f"/v1/technicians/{technician_id}/login", json=login).status_code == 200
    assert browser.post("/v1/auth/login", json=login).status_code == 200


def _boiler_visit(client: TestClient, **changes: Any) -> dict[str, Any]:
    """Ayşe's yearly boiler service, with everything a job can say about a visit."""
    place = {"address": "Ayrancı Sk. No: 5, Ankara", "lat": 39.9, "lng": 32.86}
    who = {"name": "Ayşe Kaya", "phone": "0532 111 22 33"}
    ayse = client.post("/v1/customers", json=who | place).json()["id"]
    device = {"customer_id": ayse, "name": "Baymak 24 kW", "skill": "hvac", "serial_number": "S1"}
    boiler = client.post("/v1/devices", json=device | {"next_due_on": str(TODAY)}).json()["id"]
    body = {
        "title": "Annual service",
        "skill": "hvac",
        "priority": "high",
        "duration_min": 45,
        "customer_id": ayse,
        "customer_name": who["name"],
        "customer_phone": who["phone"],
        "notes": GATE,
        "device_id": boiler,
        "maintenance": True,
        "quoted_fee_kurus": 120_000,
        **place,
    }
    created = client.post("/v1/jobs", json=body | changes)
    assert created.status_code == 201, created.text
    job: dict[str, Any] = created.json()
    return job


def _step(client: TestClient, job_id: str, *steps: str) -> None:
    for step in steps:
        r = client.post(f"/v1/jobs/{job_id}/transition", json={"to": step})
        assert r.status_code == 200, r.text


def _arrived(client: TestClient, **changes: Any) -> dict[str, Any]:
    """That visit, with the technician at the door."""
    job = _boiler_visit(client, **changes)
    assert client.post(f"/v1/jobs/{job['id']}/dispatch").status_code == 200
    _step(client, job["id"], "en_route", "on_site")
    return job


def _leave(client: TestClient, job_id: str, outcome: str, note: str | None = None) -> Any:
    body = {"outcome": outcome} | ({"note": note} if note is not None else {})
    return client.post(f"/v1/jobs/{job_id}/incomplete", json=body)


def _queue(client: TestClient) -> list[dict[str, Any]]:
    waiting: list[dict[str, Any]] = client.get("/v1/jobs", params={"status": "pending"}).json()
    return waiting


def _events(client: TestClient, job_id: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = client.get(f"/v1/jobs/{job_id}/events").json()
    return events


# --- what the technician says, and what it leaves ---


def test_a_missing_part_closes_the_visit_and_leaves_the_work_in_the_queue(
    client: TestClient, browser: TestClient
) -> None:
    ada = _technician(client)
    visit = _arrived(client, **HOURS)
    _sign_in(client, browser, ada, "ada")

    r = _leave(browser, visit["id"], "awaiting_parts", f"  {PART} ")

    assert r.status_code == 200, r.text
    left = r.json()
    assert (left["status"], left["outcome"]) == ("completed", "awaiting_parts")
    assert left["technician_id"] == ada and left["completed_at"] is not None

    [waiting] = _queue(client)
    copied = (
        *("title", "skill", "priority", "duration_min", "address", "lat", "lng"),
        *("customer_id", "customer_name", "customer_phone"),
        *("device_id", "device_label", "maintenance", "quoted_fee_kurus"),
    )
    assert {k: waiting[k] for k in copied} == {k: visit[k] for k in copied}
    assert waiting["notes"] == f"{PART} · {GATE}"  # the part first: it is what matters next
    assert waiting["follows_job_id"] == visit["id"]
    assert waiting["follows_outcome"] == "awaiting_parts" and waiting["awaiting_parts"] is True
    # It starts over: no hours promised, nobody booked, nothing done or paid.
    fresh = ("technician_id", "scheduled_start", "window_start", "report", "completed_at")
    assert [waiting[k] for k in fresh] == [None] * len(fresh)
    assert (waiting["outcome"], waiting["paid_kurus"]) == (None, 0)

    said = [(e["kind"], e["to_status"], e["note"]) for e in _events(client, visit["id"])]
    assert said[-2:] == [
        ("status_changed", "completed", None),
        ("note_added", "completed", PART),
    ]
    assert [e["kind"] for e in _events(client, waiting["id"])] == ["created"]


@pytest.mark.parametrize("outcome", ["customer_absent", "return_visit"])
def test_other_reasons_need_no_note_and_hold_nothing_up(client: TestClient, outcome: str) -> None:
    _technician(client)
    visit = _arrived(client)

    r = _leave(client, visit["id"], outcome)

    assert (r.status_code, r.json()["outcome"]) == (200, outcome)
    [waiting] = _queue(client)
    assert (waiting["follows_outcome"], waiting["awaiting_parts"]) == (outcome, False)
    assert waiting["notes"] == GATE
    assert [e["kind"] for e in _events(client, visit["id"])].count("note_added") == 0


@pytest.mark.parametrize(
    "body",
    [
        {"outcome": "awaiting_parts"},  # which part?
        {"outcome": "awaiting_parts", "note": "   "},
        {"outcome": "customer_absent", "note": "x" * 501},
        {"outcome": "customer_absent", "note": "half a \x00 note"},
        {"outcome": "finished"},
        {},
    ],
)
def test_a_reason_that_says_too_little_changes_nothing(
    client: TestClient, body: dict[str, Any]
) -> None:
    _technician(client)
    visit = _arrived(client)
    assert client.post(f"/v1/jobs/{visit['id']}/incomplete", json=body).status_code == 422
    assert client.get(f"/v1/jobs/{visit['id']}").json()["status"] == "on_site"
    assert _queue(client) == []


@pytest.mark.parametrize("so_far", [(), ("en_route",), ("en_route", "on_site")])
def test_it_can_be_said_wherever_a_visit_can_end(
    client: TestClient, so_far: tuple[str, ...]
) -> None:
    """The customer may call while the technician is still driving."""
    _technician(client)
    visit = _boiler_visit(client)
    assert client.post(f"/v1/jobs/{visit['id']}/dispatch").status_code == 200
    _step(client, visit["id"], *so_far)
    assert _leave(client, visit["id"], "customer_absent").status_code == 200
    assert len(_queue(client)) == 1


def test_only_a_visit_that_is_on_can_end_this_way(client: TestClient) -> None:
    _technician(client)
    waiting = _boiler_visit(client)
    done, called_off = _arrived(client), _arrived(client)
    _step(client, done["id"], "completed")
    _step(client, called_off["id"], "cancelled")
    left = _arrived(client)
    assert _leave(client, left["id"], "return_visit").status_code == 200
    before = [job["id"] for job in _queue(client)]

    for job in (waiting, done, called_off, left):
        refused = _leave(client, job["id"], "return_visit")
        assert (refused.status_code, refused.json()["code"]) == (409, "invalid_transition")
    assert [job["id"] for job in _queue(client)] == before


def test_a_technician_speaks_for_their_own_visit_only(
    client: TestClient, browser: TestClient
) -> None:
    _technician(client)
    visit = _arrived(client)
    assert _leave(browser, visit["id"], "customer_absent").status_code == 401
    _sign_in(client, browser, _technician(client, "bob"), "bob")
    assert _leave(browser, visit["id"], "customer_absent").status_code == 404
    assert client.get(f"/v1/jobs/{visit['id']}").json()["status"] == "on_site"


def test_an_answer_lost_on_the_way_does_not_open_a_second_follow_up(client: TestClient) -> None:
    _technician(client)
    visit = _arrived(client)
    url, body = f"/v1/jobs/{visit['id']}/incomplete", {"outcome": "return_visit"}
    first, again = (
        client.post(url, json=body, headers={"Idempotency-Key": "once"}) for _ in range(2)
    )
    assert (first.status_code, again.status_code) == (200, 200)
    assert again.json() == first.json()
    assert len(_queue(client)) == 1


# --- nothing takes it for a finished job ---


def test_the_maintenance_date_waits_for_the_visit_that_does_the_work(client: TestClient) -> None:
    _technician(client)
    visit = _arrived(client)

    _leave(client, visit["id"], "awaiting_parts", PART)

    [due] = client.get("/v1/maintenance").json()
    assert (due["device"]["next_due_on"], due["device"]["last_maintenance_on"]) == (
        str(TODAY),
        None,
    )
    [follow_up] = _queue(client)
    assert due["job"]["id"] == follow_up["id"]  # the list shows that a visit is open

    client.post(f"/v1/jobs/{follow_up['id']}/dispatch")
    _step(client, follow_up["id"], "completed")
    assert client.get("/v1/maintenance").json() == []
    [device] = client.get("/v1/devices").json()
    assert device["last_maintenance_on"] == str(TODAY)


def test_the_customer_is_not_told_that_it_is_done(client: TestClient) -> None:
    _technician(client)
    done, left = _arrived(client), _arrived(client)
    _step(client, done["id"], "completed")
    _leave(client, left["id"], "customer_absent")

    assert client.get(f"/v1/jobs/{done['id']}/message").json()["kind"] == "done"
    assert client.get(f"/v1/jobs/{left['id']}/message").json() is None
    # The next appointment is a message again, once there are hours to tell.
    [follow_up] = _queue(client)
    url = f"/v1/jobs/{follow_up['id']}"
    assert client.get(f"{url}/message").json() is None
    assert client.put(url, json=follow_up | HOURS).status_code == 200
    assert client.get(f"{url}/message").json()["kind"] == "appointment"


def test_the_report_counts_work_done_apart_from_visits_that_did_not_finish_it(
    client: TestClient,
) -> None:
    ada = _technician(client)
    done = _arrived(client)
    _step(client, done["id"], "completed")
    for outcome, note in (
        ("customer_absent", None),
        ("awaiting_parts", PART),
        ("awaiting_parts", PART),
    ):
        _leave(client, _arrived(client)["id"], outcome, note)

    report = client.get("/v1/reports").json()

    assert report["totals"] == {
        "jobs": 7,
        "completed": 1,
        "incomplete": {"customer_absent": 1, "awaiting_parts": 2, "return_visit": 0},
        "booked": 0,
        "waiting": 3,
        "cancelled": 0,
    }
    [line] = report["technicians"]
    counted = [line[k] for k in ("jobs", "completed", "incomplete", "ahead")]
    assert (line["key"], counted) == (ada, [4, 1, 3, 0])
    assert line["done_minutes"] == 45  # of the one that was done
    assert (report["skills"][0]["completed"], report["skills"][0]["ahead"]) == (1, 3)

    rows = client.get("/v1/reports/jobs").json()
    ended = [(r["status"], r["outcome"]) for r in rows if r["status"] == "completed"]
    assert sorted(ended, key=str) == [
        ("completed", "awaiting_parts"),
        ("completed", "awaiting_parts"),
        ("completed", "customer_absent"),
        ("completed", None),
    ]


# --- money ---


def test_a_price_settled_on_the_visit_is_not_quoted_again(client: TestClient) -> None:
    """The first technician took the whole price, or found it under warranty, before the
    part was missing: the second one must not be told to ask for the price once more."""
    _technician(client)
    visits = [_arrived(client) for _ in range(3)]
    reports: tuple[dict[str, Any], ...] = (
        {"fee_kurus": 120_000},
        {"under_warranty": True},
        {},  # only looked at it, so what was quoted still stands
    )
    for visit, report in zip(visits, reports, strict=True):
        filed = {"work_done": "Fan motor is dead"} | report
        assert client.put(f"/v1/jobs/{visit['id']}/report", json=filed).status_code == 200
        _leave(client, visit["id"], "awaiting_parts", PART)

    quoted = {job["follows_job_id"]: job["quoted_fee_kurus"] for job in _queue(client)}
    assert [quoted[visit["id"]] for visit in visits] == [None, None, 120_000]


def test_looking_at_it_can_still_be_reported_and_paid(client: TestClient) -> None:
    _technician(client)
    visit = _arrived(client)
    _leave(client, visit["id"], "awaiting_parts", PART)

    report = {"work_done": "Found the fault", "fee_kurus": 40_000}
    assert client.put(f"/v1/jobs/{visit['id']}/report", json=report).status_code == 200
    [owing] = client.get("/v1/jobs", params={"unpaid": True}).json()
    assert (owing["id"], owing["outcome"]) == (visit["id"], "awaiting_parts")
    cash = {"amount_kurus": 40_000, "method": "cash"}
    assert client.post(f"/v1/jobs/{visit['id']}/payments", json=cash).status_code == 201


# --- a second visit that does not finish it either ---


def test_what_was_said_before_goes_along_to_the_visit_after_next(client: TestClient) -> None:
    """The part came, and then nobody was in: whoever goes third still has to know which
    part to bring."""
    _technician(client)
    _leave(client, _arrived(client)["id"], "awaiting_parts", PART)
    [second] = _queue(client)
    url = f"/v1/jobs/{second['id']}"
    assert client.put(url, json=second | {"awaiting_parts": False}).status_code == 200
    client.post(f"{url}/dispatch")
    _leave(client, second["id"], "customer_absent", "Neighbour says after six")

    [third] = _queue(client)
    assert third["notes"] == f"Neighbour says after six · {PART} · {GATE}"
    assert (third["follows_job_id"], third["follows_outcome"]) == (second["id"], "customer_absent")
    assert third["awaiting_parts"] is False  # the part is here


def test_a_part_still_missing_is_still_waited_for_when_nobody_was_in(client: TestClient) -> None:
    ada = _technician(client)
    _leave(client, _arrived(client)["id"], "awaiting_parts", PART)
    [second] = _queue(client)
    booking = {"technician_id": ada, "scheduled_start": "2099-01-05T09:00:00+03:00"}
    booked = client.post(f"/v1/jobs/{second['id']}/assign", json=booking)
    assert booked.status_code == 200 and booked.json()["awaiting_parts"] is True  # by hand: allowed

    left = _leave(client, second["id"], "customer_absent").json()

    assert left["awaiting_parts"] is False  # that visit waits for nothing any more
    [third] = _queue(client)
    assert (third["follows_outcome"], third["awaiting_parts"]) == ("customer_absent", True)


def test_notes_that_pile_up_stay_within_what_a_job_can_hold(client: TestClient) -> None:
    _technician(client)
    visit = _arrived(client, notes="x" * 1000)
    assert _leave(client, visit["id"], "awaiting_parts", PART).status_code == 200
    [waiting] = _queue(client)
    assert len(waiting["notes"]) == 1000 and waiting["notes"].startswith(f"{PART} · xxx")
    assert client.put(f"/v1/jobs/{waiting['id']}", json=waiting).status_code == 200
    assert client.get(f"/v1/jobs/{visit['id']}").json()["notes"] == "x" * 1000


# --- waiting for a part ---


def test_the_office_says_when_the_part_is_here(client: TestClient) -> None:
    _technician(client)
    _leave(client, _arrived(client)["id"], "awaiting_parts", PART)
    [waiting] = _queue(client)
    url = f"/v1/jobs/{waiting['id']}"

    moved = client.put(url, json=waiting | {"address": "Kızılay, Ankara"}).json()
    assert moved["awaiting_parts"] is True  # another edit does not say the part came
    here = client.put(url, json=moved | {"awaiting_parts": False}).json()

    assert here == moved | {"awaiting_parts": False}  # nothing else, the link included
    assert [e["kind"] for e in _events(client, waiting["id"])] == ["created", "edited", "edited"]


def test_a_job_that_is_over_waits_for_nothing(client: TestClient) -> None:
    _technician(client)
    held = _boiler_visit(client, awaiting_parts=True)
    called_off = _boiler_visit(client, awaiting_parts=True)
    assert held["awaiting_parts"] is called_off["awaiting_parts"] is True
    client.post(f"/v1/jobs/{held['id']}/dispatch")
    _step(client, held["id"], "completed")
    _step(client, called_off["id"], "cancelled")
    for job in (held, called_off):
        assert client.get(f"/v1/jobs/{job['id']}").json()["awaiting_parts"] is False


DAY = date(2026, 12, 7)
SIX = datetime.combine(DAY, time(6), OPERATING_TZ)


def _plan(jobs: list[Job], crew: list[Technician]) -> Any:
    return DispatchEngine().dispatch_all(jobs, crew, {}, SIX, solve_seconds=0.2)


def test_a_run_leaves_a_job_whose_part_is_missing_and_says_so() -> None:
    ada = Technician("Ada", 5, frozenset({"x"}))
    ready, held = Job("Ready", "x"), Job("Held", "x", awaiting_parts=True)

    plan = _plan([ready, held], [ada])

    assert [a.job_id for a in plan.assignments] == [ready.id]
    [left] = plan.report.unplaced
    assert (left.job_id, left.reason) == (held.id, UnplacedReason.AWAITING_PARTS)
    assert held.status is JobStatus.PENDING
    # The comparison is with the same work: nobody is sent without the part there either.
    assert (plan.report.considered, plan.report.baseline_placed) == (2, 1)

    held.awaiting_parts = False
    assert [a.job_id for a in _plan([held], [ada]).assignments] == [held.id]


def test_the_missing_part_is_told_before_any_other_reason() -> None:
    nobody_can = Job("Held", "solar", awaiting_parts=True)
    left = explain_unplaced(nobody_can, [Technician("Ada", 5, frozenset({"x"}))], {}, SIX)
    assert left.reason is UnplacedReason.AWAITING_PARTS


def test_people_may_book_a_job_before_its_part_is_here() -> None:
    """It is promised for Thursday, and so is the customer."""
    ada = Technician("Ada", 5, frozenset({"x"}))
    held = Job("Held", "x", awaiting_parts=True)
    ada.take(held, SIX + timedelta(hours=3), [])
    assert (held.status, held.awaiting_parts) == (JobStatus.ASSIGNED, True)
    held.unassign()
    assert held.awaiting_parts  # back in the queue, and still without the part
