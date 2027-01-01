"""Messages to customers: the right number, the right words, and a line in the history
when somebody opens one."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatch_engine.domain import (
    MESSAGE_FIELDS,
    OPERATING_TZ,
    STANDARD_MESSAGES,
    Company,
    GeoPoint,
    Job,
    JobStatus,
    MessageKind,
    ServiceReport,
    Technician,
    TimeWindow,
    UnknownMessageField,
    expected_arrival,
    local_day,
    message_for,
    own_wording,
    whatsapp_number,
)

DAY = date(2027, 1, 6)  # a Wednesday
FIRM = Company(name="Ada Klima", phone="0312 000 00 00")
ELIF = Technician("Elif Demir", 5, frozenset({"kombi"}), home=GeoPoint(39.92, 32.85))
PASSWORD = "correct horse battery"


def at(hour: int, minute: int = 0, day: date = DAY) -> datetime:
    return datetime.combine(day, time(hour, minute), OPERATING_TZ)


def booked(**changes: Any) -> Job:
    """Ayşe's visit: promised 13-17, booked on Elif at 14:10."""
    fields: dict[str, Any] = {
        "customer_name": "Ayşe Kaya",
        "customer_phone": "0532 111 22 33",
        "window": TimeWindow(at(13), at(17)),
        "location": GeoPoint(39.90, 32.86),
    }
    job = Job("Kombi bakımı", "kombi", **(fields | changes))
    job.assign_to(ELIF.id, at(14, 10))
    return job


def text_of(job: Job, **given: Any) -> str:
    told: dict[str, Any] = {"company": FIRM, "technician": ELIF, "arrival": None, "now": at(8)}
    message = message_for(job, **(told | given))
    assert message is not None
    return message.text


# --- the number ---


@pytest.mark.parametrize(
    "written",
    [
        "0532 111 22 33",
        "532 111 22 33",
        "(0532) 111-22-33",
        "+90 532 111 22 33",
        "+90 (0532) 111 22 33",
        "0090 532 111 22 33",
        "905321112233",
        " 0532 111 22 33 (eşi) ",
    ],
)
def test_a_turkish_mobile_is_one_number_however_it_is_written(written: str) -> None:
    assert whatsapp_number(written) == "905321112233"


@pytest.mark.parametrize(
    ("written", "number"),
    [
        ("+49 1511 234 56 78", "4915112345678"),
        ("0049 1511 234 56 78", "4915112345678"),
        ("+1 (905) 555-0100", "19055550100"),  # 905 is an area code there, not Turkey
        ("+43 1234567 8", "4312345678"),  # ten digits, and still not a Turkish number
        ("+90 000 576 69 64", "900005766964"),  # the demo's: real to look at, nobody's
    ],
)
def test_numbers_from_abroad_keep_their_country(written: str, number: str) -> None:
    assert whatsapp_number(written) == number


@pytest.mark.parametrize(
    "written",
    [
        None,
        "",
        "yok",
        "0312 444 55 66",  # a landline
        "+90 312 444 55 66",
        "0850 222 33 44",
        "444 1 234",
        "0532 111 22",  # a digit short
        "+90 532 111 22 3",
        "0532 111 22 33 / 0533 444 55 66",  # which one?
    ],
)
def test_a_number_whatsapp_cannot_open_is_none(written: str | None) -> None:
    assert whatsapp_number(written) is None


# --- what it says ---


def test_the_appointment_is_told_as_the_hours_promised() -> None:
    message = message_for(booked(), FIRM, ELIF, None, at(8))

    assert message is not None and message.kind is MessageKind.APPOINTMENT
    assert message.text == (
        "Sayın Ayşe Kaya,\n"
        "Servis randevunuz: 6 Ocak Çarşamba, 13:00–17:00 arası.\n"
        "Değişiklik için: 0312 000 00 00\n"
        "Ada Klima"
    )
    link = urlsplit(message.url or "")
    assert (link.scheme, link.netloc, link.path) == ("https", "wa.me", "/905321112233")
    assert parse_qs(link.query) == {"text": [message.text]}
    assert "+" not in link.query and "%0A" in link.query  # WhatsApp shows a "+" as a plus


def test_without_promised_hours_the_booked_time_is_told_roughly() -> None:
    assert "6 Ocak Çarşamba, 14:10 civarı." in text_of(booked(window=None))
    job = booked(window=None)
    job.scheduled_start = at(9, 17)  # the optimizer's times are this exact, a visit is not
    assert "09:15 civarı" in text_of(job)
    over_days = TimeWindow(at(8), at(17, day=DAY + timedelta(days=2)))
    assert "6 Ocak Çarşamba, 14:10 civarı." in text_of(booked(window=over_days))


def test_an_appointment_is_offered_before_anyone_is_assigned_and_until_it_is_over() -> None:
    waiting = Job("Arıza", "kombi", window=TimeWindow(at(13), at(17)))
    assert message_for(waiting, FIRM, None, None, at(16, 59)) is not None
    assert message_for(waiting, FIRM, None, None, at(17)) is None
    assert message_for(Job("Arıza", "kombi"), FIRM, None, None, at(8)) is None  # no day yet


def test_on_the_way_says_who_comes_and_when() -> None:
    job = booked()
    job.transition_to(JobStatus.EN_ROUTE)
    assert text_of(job, arrival=at(13, 40)) == (
        "Sayın Ayşe Kaya,\nTeknisyenimiz Elif Demir yola çıktı.\nTahmini varış: 13:40\nAda Klima"
    )


@pytest.mark.parametrize("arrival", [None, at(13, 40)])
def test_an_arrival_nobody_can_tell_is_left_out(arrival: datetime | None) -> None:
    """Unknown, or already past: a line without its answer is not written at all."""
    job = booked()
    job.transition_to(JobStatus.EN_ROUTE)
    text = text_of(job, arrival=arrival, now=at(13, 40))
    assert text == "Sayın Ayşe Kaya,\nTeknisyenimiz Elif Demir yola çıktı.\nAda Klima"


def test_done_says_what_it_cost_and_what_is_still_owed() -> None:
    job = booked(quoted_fee_kurus=85_000)
    job.transition_to(JobStatus.COMPLETED)
    assert "Ücret" not in text_of(job)  # no report yet: what was quoted is not what it cost

    job.file_report(ServiceReport("Temizlendi", fee_kurus=125_050))
    assert text_of(job) == (
        "Sayın Ayşe Kaya,\n"
        "Servis işleminiz tamamlandı.\n"
        "Ücret: 1.250,50 TL\n"
        "Sorunuz olursa: 0312 000 00 00\n"
        "Ada Klima"
    )
    job.record_payment(100_000)
    assert "Ücret: 1.250,50 TL (kalan 250,50 TL)" in text_of(job)
    job.record_payment(25_050)
    assert "Ücret: 1.250,50 TL (ödendi)" in text_of(job)

    job.paid_kurus = 0
    job.file_report(ServiceReport("Temizlendi", under_warranty=True))
    assert "Ücret" not in text_of(job)


@pytest.mark.parametrize("status", [JobStatus.ON_SITE, JobStatus.CANCELLED])
def test_there_is_nothing_to_tell_at_the_door_or_after_a_cancellation(status: JobStatus) -> None:
    job = booked()
    job.transition_to(JobStatus.EN_ROUTE)
    job.transition_to(status)
    assert message_for(job, FIRM, ELIF, None, at(8)) is None


def test_little_is_known_and_the_rest_still_reads_well() -> None:
    job = booked(customer_name=" ", customer_phone="0312 444 55 66")
    message = message_for(job, None, None, None, at(8))
    assert message is not None
    assert message.text == "Servis randevunuz: 6 Ocak Çarşamba, 13:00–17:00 arası."
    assert message.url is None  # the caller sees there is a message, and no mobile for it


def test_the_firms_own_words_are_filled_in() -> None:
    own = {
        MessageKind.APPOINTMENT: "Merhaba {MUSTERI}!\n\n{iş}: { Gün } {saat}\nÜcret {ücret}, "
        "teknisyen {teknisyen}\nAdres {firma}"
    }
    job = booked(quoted_fee_kurus=85_000, customer_name="{firma}")
    assert text_of(job, company=Company("Ada Klima", messages=own)) == (
        # A customer's name is only a name, whatever is written in it.
        "Merhaba {firma}!\n\nKombi bakımı: 6 Ocak Çarşamba 13:00–17:00 arası\n"
        "Ücret 850 TL, teknisyen Elif Demir\nAdres Ada Klima"
    )


def test_wording_that_leaves_nothing_to_say_gives_way_to_the_standard() -> None:
    """One line with everything on it, for a job whose price nobody was told."""
    own = {MessageKind.APPOINTMENT: "{müşteri}, {gün} {saat}, {ücret}"}
    firm = Company(FIRM.name, phone=FIRM.phone, messages=own)
    assert text_of(booked(), company=firm) == text_of(booked())
    assert text_of(booked(quoted_fee_kurus=85_000), company=firm).endswith("arası, 850 TL")


def test_every_field_offered_can_be_filled_in() -> None:
    every = " ".join(f"{{{name}}}" for name in MESSAGE_FIELDS)
    firm = Company("Ada Klima", phone="0312 000 00 00", messages={MessageKind.ON_THE_WAY: every})
    job = booked(quoted_fee_kurus=85_000)
    job.transition_to(JobStatus.EN_ROUTE)
    assert text_of(job, company=firm, arrival=at(13, 40)) == (
        "Ayşe Kaya Kombi bakımı Elif Demir 6 Ocak Çarşamba 13:00–17:00 arası 13:40 850 TL "
        "Ada Klima 0312 000 00 00"
    )


def test_the_standard_texts_only_inform() -> None:
    """Consent is needed (İYS) for a message that advertises, or that greets to be
    remembered: the ready-made ones do neither, and ask for nothing unknown."""
    assert set(STANDARD_MESSAGES) == set(MessageKind)
    for text in STANDARD_MESSAGES.values():
        own_wording({MessageKind.DONE: text + "!"})
        for word in ("indirim", "kampanya", "fırsat", "teşekkür", "tercih", "bakım"):
            assert word not in text.lower()


def test_only_wording_of_their_own_is_kept() -> None:
    standard = STANDARD_MESSAGES[MessageKind.DONE]
    texts = {
        MessageKind.APPOINTMENT: "  \n",
        MessageKind.ON_THE_WAY: " Yoldayız {müşteri}  \r\n{varış}\n",
        MessageKind.DONE: standard.replace("\n", "\r\n") + "\n",
    }
    assert own_wording(texts) == {MessageKind.ON_THE_WAY: "Yoldayız {müşteri}\n{varış}"}


def test_a_field_that_does_not_exist_is_refused() -> None:
    with pytest.raises(UnknownMessageField, match="{isim}.*{müşteri}"):
        own_wording({MessageKind.DONE: "Merhaba {isim}"})


# --- when they arrive ---


def test_arrival_is_the_drive_from_where_they_set_off() -> None:
    job = booked(window=None)
    earlier = Job("Önceki", "kombi", location=GeoPoint(39.99, 32.64))
    earlier.assign_to(ELIF.id, at(10))
    later = Job("Sonraki", "kombi", location=GeoPoint(39.90, 32.86))
    later.assign_to(ELIF.id, at(16))

    from_home = expected_arrival(job, ELIF, [job, later], at(13, 1))
    from_earlier = expected_arrival(job, ELIF, [later, job, earlier], at(13, 1))

    assert from_home == at(13, 10)  # 8 minutes' drive, said in steps of five
    assert from_earlier is not None and from_earlier > at(14)


def test_nobody_is_told_to_expect_them_before_the_hours_promised() -> None:
    job = booked()
    assert expected_arrival(job, ELIF, [job], at(11)) == at(13)
    assert expected_arrival(job, ELIF, [job], at(13, 1)) == at(13, 10)


def test_no_arrival_without_both_ends_of_the_drive() -> None:
    nowhere, somewhere = booked(location=None), booked()
    no_base = Technician("Can", 5, frozenset({"kombi"}), id=ELIF.id)
    assert expected_arrival(nowhere, ELIF, [nowhere], at(13)) is None
    assert expected_arrival(somewhere, no_base, [somewhere], at(13)) is None
    # Called off by the office between reading the job and reading the day.
    assert expected_arrival(somewhere, ELIF, [], at(13)) is None


# --- over the API ---


@pytest.fixture
def browser(app: FastAPI) -> Iterator[TestClient]:
    """A client with no API key: it has to sign in like a person."""
    with TestClient(app, base_url="https://testserver") as c:
        yield c


TOMORROW = local_day(datetime.now(UTC)) + timedelta(days=1)


def technician(client: TestClient, name: str) -> dict[str, str]:
    body = {"name": name, "max_jobs": 5, "skills": ["kombi"], "home_lat": 39.92, "home_lng": 32.85}
    created = client.post("/v1/technicians", json=body).json()
    login = {"email": f"{name.lower()}@pilot.test", "password": PASSWORD}
    assert client.put(f"/v1/technicians/{created['id']}/login", json=login).status_code == 200
    return {"id": created["id"], **login}


def assigned(client: TestClient, technician_id: str, **fields: Any) -> str:
    job = {
        "title": "Kombi bakımı",
        "skill": "kombi",
        "customer_name": "Ayşe Kaya",
        "customer_phone": "0532 111 22 33",
        "lat": 39.90,
        "lng": 32.86,
    }
    created = client.post("/v1/jobs", json=job | fields).json()
    slot = {"technician_id": technician_id, "scheduled_start": at(10, day=TOMORROW).isoformat()}
    assert client.post(f"/v1/jobs/{created['id']}/assign", json=slot).status_code == 200
    return str(created["id"])


def move(client: TestClient, job_id: str, *steps: str) -> None:
    for step in steps:
        assert client.post(f"/v1/jobs/{job_id}/transition", json={"to": step}).status_code == 200


def sign_in(browser: TestClient, who: dict[str, str]) -> None:
    login = {"email": who["email"], "password": who["password"]}
    assert browser.post("/v1/auth/login", json=login).status_code == 200


def test_the_message_follows_the_job(client: TestClient) -> None:
    client.put("/v1/company", json={"name": "Ada Klima"})
    job_id = assigned(client, technician(client, "Elif")["id"])

    def message() -> Any:
        return client.get(f"/v1/jobs/{job_id}/message").json()

    assert message()["kind"] == "appointment"
    assert message()["url"].startswith("https://wa.me/905321112233?text=Say%C4%B1n%20Ay%C5%9Fe")
    move(client, job_id, "en_route")
    assert message()["kind"] == "on_the_way"
    # The drive is known (home and the job are on the map), so the time is there too.
    assert "Teknisyenimiz Elif yola çıktı.\nTahmini varış: " in message()["text"]
    move(client, job_id, "on_site")
    assert message() is None
    move(client, job_id, "completed")
    assert message()["kind"] == "done"


def test_an_opened_message_is_in_the_history_once(client: TestClient) -> None:
    job_id = assigned(client, technician(client, "Elif")["id"])
    url, body = f"/v1/jobs/{job_id}/messages", {"kind": "appointment"}

    # Sent twice with one key: the answer to the first was lost on a weak connection.
    sent = [client.post(url, json=body, headers={"Idempotency-Key": "k"}) for _ in range(2)]

    assert [r.status_code for r in sent] == [201, 201]
    event = client.get(f"/v1/jobs/{job_id}/events").json()[-1]
    assert sent[0].json() == sent[1].json() == event
    assert (event["kind"], event["note"]) == ("message_opened", "appointment")
    assert event["from_status"] == event["to_status"] == "assigned"
    kinds = [e["kind"] for e in client.get(f"/v1/jobs/{job_id}/events").json()]
    assert kinds.count("message_opened") == 1
    assert client.post(url, json={"kind": "discount"}).status_code == 422


def test_a_technician_has_their_own_jobs_messages(client: TestClient, browser: TestClient) -> None:
    ada, bob = technician(client, "Ada"), technician(client, "Bob")
    mine, theirs = assigned(client, ada["id"]), assigned(client, bob["id"])
    no_phone = {"title": "Petek", "skill": "kombi"}
    unreachable = client.post("/v1/jobs", json=no_phone).json()["id"]
    slot = {"technician_id": ada["id"], "scheduled_start": at(14, day=TOMORROW).isoformat()}
    client.post(f"/v1/jobs/{unreachable}/assign", json=slot)
    sign_in(browser, ada)

    listed = {job["id"]: job for job in browser.get("/v1/me/jobs").json()}
    assert listed[mine]["message"] == browser.get(f"/v1/jobs/{mine}/message").json()
    assert listed[mine]["message"]["kind"] == "appointment"
    assert listed[unreachable]["message"]["url"] is None  # no phone number on the job

    move(browser, mine, "en_route")
    [now] = [j for j in browser.get("/v1/me/jobs").json() if j["id"] == mine]
    assert now["message"]["kind"] == "on_the_way" and "Tahmini varış" in now["message"]["text"]
    opened = browser.post(f"/v1/jobs/{mine}/messages", json={"kind": "on_the_way"})
    assert opened.status_code == 201

    for job_id in (theirs, str(uuid4())):
        assert browser.get(f"/v1/jobs/{job_id}/message").status_code == 404
        refused = browser.post(f"/v1/jobs/{job_id}/messages", json={"kind": "on_the_way"})
        assert refused.status_code == 404


def test_nobody_reads_or_opens_a_message_without_signing_in(
    client: TestClient, browser: TestClient
) -> None:
    job_id = assigned(client, technician(client, "Elif")["id"])
    assert browser.get(f"/v1/jobs/{job_id}/message").status_code == 401
    assert browser.post(f"/v1/jobs/{job_id}/messages", json={"kind": "done"}).status_code == 401


def test_the_office_writes_its_own_text_and_gets_the_standard_one_back(client: TestClient) -> None:
    before = client.get("/v1/company").json()  # nobody has filled anything in yet
    assert before["name"] == ""
    assert before["messages"] == {k.value: text for k, text in STANDARD_MESSAGES.items()}

    own = before["messages"] | {"appointment": "Merhaba {müşteri}, {gün} {saat} geliyoruz."}
    saved = client.put("/v1/company", json={"name": "Ada Klima", "messages": own})
    assert saved.json()["messages"] == client.get("/v1/company").json()["messages"] == own
    job_id = assigned(
        client,
        technician(client, "Elif")["id"],
        window_start=at(10, day=TOMORROW).isoformat(),
        window_end=at(12, day=TOMORROW).isoformat(),
    )
    text = client.get(f"/v1/jobs/{job_id}/message").json()["text"]
    assert text.startswith("Merhaba Ayşe Kaya, ") and text.endswith("10:00–12:00 arası geliyoruz.")

    emptied = client.put("/v1/company", json={"name": "Ada Klima", "messages": {"appointment": ""}})
    assert emptied.json()["messages"] == before["messages"]


@pytest.mark.parametrize(
    ("messages", "status"),
    [
        ({"done": "Merhaba {isim}"}, 409),
        ({"done": "x" * 601}, 422),
        ({"done": "a\x00b"}, 422),
        ({"advert": "Kampanya!"}, 422),
    ],
)
def test_a_text_that_cannot_be_used_is_refused(
    client: TestClient, messages: dict[str, str], status: int
) -> None:
    refused = client.put("/v1/company", json={"name": "Ada Klima", "messages": messages})
    assert refused.status_code == status
    if status == 409:
        assert refused.json()["code"] == "unknown_message_field"
    assert client.get("/v1/company").json()["name"] == ""  # nothing was saved


def test_the_slip_does_not_carry_the_message_texts(client: TestClient) -> None:
    client.put("/v1/company", json={"name": "Ada Klima"})
    job_id = assigned(client, technician(client, "Elif")["id"])
    assert "messages" not in client.get(f"/v1/jobs/{job_id}/slip").json()["company"]
