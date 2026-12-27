"""CSV import: the files Turkish Excel writes, bad rows, re-imports and map links."""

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
