"""CSV import: the files Turkish Excel writes, bad rows, re-imports, map links and
whose device each row is."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from dispatch_engine.api.csv_import import parse_place
from dispatch_engine.domain import GeoPoint


def upload(
    client: TestClient, kind: str, text: str, encoding: str = "utf-8", preview: bool = False
) -> Any:
    path = f"/v1/{kind}/import" + ("/preview" if preview else "")
    return client.post(path, content=text.encode(encoding), headers={"Content-Type": "text/csv"})


CUSTOMERS = (
    "Ad;Soyad;Telefon;Adres;Konum;Not;Vergi No\r\n"
    "Ayşe;Işık;0532 123 45 67;Çankaya;39.9208, 32.8541;zil bozuk;123\r\n"
    "Mehmet;Öz;;Keçiören;;;\r\n"
    ";;;;;;\r\n"
)


def test_turkish_excel_file_is_previewed_then_added_once(client: TestClient) -> None:
    preview = upload(client, "customers", CUSTOMERS, encoding="cp1254", preview=True)
    assert preview.status_code == 200
    body = preview.json()
    assert body["added"] == 2
    assert body["names"] == ["Ayşe Işık", "Mehmet Öz"]
    assert body["without_location"] == 1
    assert body["ignored_columns"] == ["Vergi No"]
    assert client.get("/v1/customers").json() == []  # a preview writes nothing

    assert upload(client, "customers", CUSTOMERS, encoding="cp1254").json()["added"] == 2
    stored = client.get("/v1/customers").json()
    ayse = next(c for c in stored if c["name"] == "Ayşe Işık")
    assert (ayse["lat"], ayse["lng"], ayse["notes"]) == (39.9208, 32.8541, "zil bozuk")

    # the same file again, saved differently and with the number written another way
    retyped = CUSTOMERS.replace("0532 123 45 67", "+90 532 123 4567")
    again = upload(client, "customers", retyped, encoding="utf-8-sig").json()
    assert again["added"] == 0
    assert [s["row"] for s in again["skipped"]] == [2, 3]
    assert len(client.get("/v1/customers").json()) == 2


def test_bad_rows_are_listed_by_row_and_column_and_the_rest_added(client: TestClient) -> None:
    pinned = "https://www.google.com/maps/place/X/@39.9,32.8,15z/data=!3d39.91!4d32.86"
    text = (
        "Ad,Telefon,Konum\n"
        ",0532 000 00 00,\n"
        "Ali,9.05E+11,\n"
        "Veli,,https://maps.app.goo.gl/AbC123\n"
        "Can,,ortada\n"
        "Deniz,,,fazla\n"
        f"{'x' * 101},,\n"
        f'Ece,,"{pinned}"\n'
    )
    body = upload(client, "customers", text).json()
    assert [(e["row"], e["column"], e["code"]) for e in body["errors"]] == [
        (2, "Ad", "missing"),
        (3, "Telefon", "phone_mangled"),
        (4, "Konum", "short_link"),
        (5, "Konum", "invalid_location"),
        (6, None, "extra_cells"),
        (7, "Ad", "too_long"),
    ]
    assert body["added"] == 1
    assert [(c["name"], c["lat"]) for c in client.get("/v1/customers").json()] == [("Ece", 39.91)]


@pytest.mark.parametrize(
    ("content", "status", "code"),
    [
        (b"PK\x03\x04workbook", 422, "spreadsheet_file"),
        (b"Telefon;Adres\n1;x\n", 422, "missing_column"),
        (b'Ad\n"unclosed\n', 422, "unreadable_file"),
        (b"Ad\n" + b"a\n" * 5001, 422, "too_many_rows"),
        (b"Ad\n" + b"a\n" * 600_000, 413, "file_too_large"),
    ],
    ids=["workbook", "no-name-column", "unclosed-quote", "too-many-rows", "too-large"],
)
def test_a_file_that_cannot_be_read_is_refused_whole(
    client: TestClient, content: bytes, status: int, code: str
) -> None:
    response = client.post("/v1/customers/import", content=content)
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert client.get("/v1/customers").json() == []


def test_technicians_file_reads_shifts_and_unifies_skill_spelling(client: TestClient) -> None:
    existing = {"name": "Mevcut", "max_jobs": 3, "skills": ["Kombi"]}
    assert client.post("/v1/technicians", json=existing).status_code == 201
    text = (
        "Ad,Beceriler,En fazla iş,Mesai başlangıcı,Mesai bitişi,Konum\n"
        'Hakan Aslan,"kombi, Klima",,8,17.30,"39.92, 32.85"\n'
        "Selin Kaya,klima,5,18:00,09:00,\n"
        "mevcut,kombi,,,,\n"
        "Umut Acar,,,,,\n"
    )
    body = upload(client, "technicians", text, encoding="utf-8-sig").json()
    assert body["added"] == 1
    assert [(e["row"], e["column"], e["code"]) for e in body["errors"]] == [
        (3, "Mesai bitişi", "shift_order"),
        (5, "Beceriler", "missing"),
    ]
    assert [s["name"] for s in body["skipped"]] == ["mevcut"]
    hakan = next(t for t in client.get("/v1/technicians").json() if t["name"] == "Hakan Aslan")
    assert hakan["skills"] == ["Klima", "Kombi"]
    assert (hakan["max_jobs"], hakan["shift_start"], hakan["shift_end"]) == (
        40,  # none written: room for days booked ahead
        "08:00:00",
        "17:30:00",
    )
    assert (hakan["home_lat"], hakan["home_lng"]) == (39.92, 32.85)


def test_import_needs_a_signed_in_caller(client: TestClient) -> None:
    del client.headers["X-API-Key"]
    assert upload(client, "customers", "Ad\nx\n").status_code == 401
    assert upload(client, "technicians", "Ad\nx\n", preview=True).status_code == 401
    assert upload(client, "devices", "Ad;Cihaz;Tür\nx;y;z\n").status_code == 401


def _owner(client: TestClient, name: str, **fields: str) -> str:
    created = client.post("/v1/customers", json={"name": name} | fields)
    return str(created.json()["id"])


def _roster(client: TestClient, *skills: str) -> None:
    body = {"name": "Usta", "max_jobs": 5, "skills": list(skills)}
    assert client.post("/v1/technicians", json=body).status_code == 201


def test_devices_go_to_their_registered_owner_once(client: TestClient) -> None:
    _roster(client, "kombi", "klima")
    ayse = _owner(client, "Ayşe Işık", phone="0532 123 45 67")
    mehmet = _owner(client, "Mehmet Öz")  # no phone on record
    text = (
        "Müşteri;Telefon;Marka;Model;Tür;Seri No;Son bakım;Sonraki bakım;Periyot (ay);"
        "Garanti bitiş;Vergi No\r\n"
        "Ayşe Işık;+90 532 123 45 67;Vaillant;ecoTEC 24;Kombi;SN-1;15.03.2025;;;01.06.2027;1\r\n"
        "Mehmet Öz;0544 000 00 00;Daikin;;klima;;;2026-01-20;6 ay;;\r\n"
    )

    preview = upload(client, "devices", text, encoding="cp1254", preview=True).json()
    assert (preview["added"], preview["errors"], preview["unknown_skills"]) == (2, [], [])
    assert preview["names"][0] == "Ayşe Işık: Vaillant ecoTEC 24 · SN-1"
    assert preview["ignored_columns"] == ["Vergi No"]
    assert client.get("/v1/devices").json() == []  # a preview writes nothing

    assert upload(client, "devices", text, encoding="cp1254").json()["added"] == 2
    stored = {d["customer_id"]: d for d in client.get("/v1/devices").json()}
    boiler, split = stored[ayse], stored[mehmet]
    assert (boiler["skill"], boiler["last_maintenance_on"]) == ("kombi", "2025-03-15")
    assert (boiler["next_due_on"], boiler["interval_months"]) == ("2026-03-15", 12)
    assert boiler["warranty_until"] == "2027-06-01"
    assert (split["name"], split["next_due_on"], split["interval_months"]) == (
        "Daikin",
        "2026-01-20",
        6,
    )
    due = client.get("/v1/maintenance", params={"by": "2026-03-15"}).json()
    assert [item["customer"]["name"] for item in due] == ["Mehmet Öz", "Ayşe Işık"]

    again = upload(client, "devices", text, encoding="utf-8-sig").json()
    assert (again["added"], [s["row"] for s in again["skipped"]]) == (0, [2, 3])
    assert len(client.get("/v1/devices").json()) == 2


def test_an_imported_type_is_spelled_as_the_technicians_skill(client: TestClient) -> None:
    _roster(client, "Kombi")
    ali = _owner(client, "Ali Kaya")
    body = {"customer_id": ali, "name": "Eski", "skill": "kombi"}  # typed by hand
    assert client.post("/v1/devices", json=body).status_code == 201

    assert (
        upload(client, "devices", "Müşteri;Cihaz;Tür\nAli Kaya;Yeni;KOMBİ\n").json()["added"] == 1
    )

    skills = {d["name"]: d["skill"] for d in client.get("/v1/devices").json()}
    assert skills["Yeni"] == "Kombi"


def test_a_device_row_that_could_be_the_wrong_persons_is_left_out(client: TestClient) -> None:
    _roster(client, "kombi")
    _owner(client, "Ali Kaya", phone="0532 000 00 01")
    first = _owner(client, "Veli Can", address="A Sokak 1")
    second = _owner(client, "Veli Can", address="B Sokak 2")
    text = (
        "Müşteri,Telefon,Adres,Cihaz,Tür,Son bakım,Periyot\n"
        "Kimse Yok,,,Kombi,kombi,,\n"
        "Ayla Kaya,0532 000 00 01,,Kombi,kombi,,\n"  # the phone is Ali's
        "Veli Can,,,Kombi,kombi,,\n"
        "Ali Kaya,,,Kombi,kombi,3/15/2026,0\n"
        "Ali Kaya,,,,,,\n"
        ",,,Kombi,kombi,,\n"
        "Ali Kaya,9.05E+11,,Kombi,kombi,,\n"
        "Veli Can,,b sokak 2,Kombi,Split,,\n"
    )

    body = upload(client, "devices", text).json()

    assert [(e["row"], e["column"], e["code"]) for e in body["errors"]] == [
        (2, "Müşteri", "customer_not_found"),
        (3, "Müşteri", "customer_not_found"),
        (4, "Müşteri", "customer_ambiguous"),
        (5, "Son bakım", "invalid_date"),
        (5, "Periyot", "invalid_interval"),
        (6, "Cihaz", "missing"),
        (6, "Tür", "missing"),
        (7, "Müşteri", "missing"),
        (8, "Telefon", "phone_mangled"),
    ]
    assert (body["added"], body["without_due_date"], body["unknown_skills"]) == (1, 1, ["Split"])
    owners = [d["customer_id"] for d in client.get("/v1/devices").json()]
    assert owners == [second] and first != second


def test_a_device_already_on_record_is_not_added_again(client: TestClient) -> None:
    ali = _owner(client, "Ali Kaya")
    body = {"customer_id": ali, "name": "Bosch kombi", "skill": "kombi"}
    assert client.post("/v1/devices", json=body).status_code == 201  # no serial number
    text = (
        "Müşteri;Cihaz;Tür;Seri No\n"
        "Ali Kaya;bosch kombi;kombi;SN-9\n"  # the same one, now with its serial
        "Ali Kaya;Daikin;klima;A1\n"
        "Ali Kaya;Daikin;klima;A2\n"  # a second unit of the same model
        "Ali Kaya;Daikin;klima;a-1\n"  # the first again
    )

    result = upload(client, "devices", text).json()

    assert (result["added"], [s["row"] for s in result["skipped"]]) == (2, [2, 5])


@pytest.mark.parametrize(
    "header", ["Cihaz;Tür", "Müşteri;Tür", "Müşteri;Cihaz"], ids=["owner", "device", "type"]
)
def test_a_device_file_without_a_needed_column_is_refused(client: TestClient, header: str) -> None:
    response = upload(client, "devices", f"{header}\nx;y\n")
    assert (response.status_code, response.json()["code"]) == (422, "missing_column")


@pytest.mark.parametrize(
    "text",
    [
        "39.9208, 32.8541",
        "39.9208;32.8541",
        "39.9208 32.8541",
        "https://maps.google.com/?q=39.9208,32.8541",
        "https://www.google.com/maps/search/39.9208,+32.8541",
        "https://www.google.com/maps/place/A/@40.0,33.0,17z/data=!3d39.9208!4d32.8541",
        "https://www.google.com/maps/@39.9208,32.8541,15z",
        "https://www.openstreetmap.org/?mlat=39.9208&mlon=32.8541#map=17/39.9/32.8",
        "https://www.openstreetmap.org/#map=17/39.9208/32.8541",
        "https://maps.apple.com/?ll=39.9208%2C32.8541",
        "geo:39.9208,32.8541",
    ],
)
def test_reads_a_place_from_coordinates_or_a_map_link(text: str) -> None:
    assert parse_place(text) == GeoPoint(39.9208, 32.8541)
