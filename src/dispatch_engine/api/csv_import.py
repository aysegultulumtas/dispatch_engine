"""Reading a spreadsheet's CSV export into records to add.

This handles the file: encoding, separator, headers, cell formats and which rows
are already there. What a record may contain is still decided by the same request
schemas the single-record endpoints use."""

import csv
import io
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, time
from typing import Any
from urllib.parse import unquote
from uuid import UUID

from pydantic import ValidationError

from dispatch_engine.domain import Customer, Device, GeoPoint, Technician

from .schemas import (
    CustomerCreate,
    DeviceDetails,
    ImportResult,
    ImportRowError,
    ImportSkippedRow,
    TechnicianCreate,
)

MAX_BYTES = 1_000_000  # several thousand rows
MAX_ROWS = 5000
# Open jobs of every day count, so room for about a week of visits; the shift limits
# each day. The technician form starts from the same number.
DEFAULT_MAX_JOBS = 40

# The upload is the raw file, so the API docs have to be told about it.
CSV_BODY: dict[str, Any] = {
    "requestBody": {"required": True, "content": {"text/csv": {"schema": {"type": "string"}}}}
}


class ImportRejected(Exception):
    """The file as a whole cannot be read, so no row was looked at."""

    def __init__(self, code: str, detail: str, status_code: int = 422) -> None:
        super().__init__(detail)
        self.code = code
        self.status_code = status_code


class _CellError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# Headers are matched through match_key, so "Mesai başlangıcı" is "mesaibaslangici".
_CUSTOMER_COLUMNS = {
    "name": ("ad", "adsoyad", "adisoyadi", "musteri", "musteriadi", "unvan", "name"),
    "surname": ("soyad", "soyadi", "surname"),
    "phone": ("telefon", "tel", "gsm", "cep", "ceptelefonu", "telefonno", "phone"),
    "address": ("adres", "address"),
    "location": ("konum", "koordinat", "location"),
    "notes": ("not", "notlar", "aciklama", "notes"),
}
_TECHNICIAN_COLUMNS = {
    "name": ("ad", "adsoyad", "adisoyadi", "teknisyen", "name"),
    "surname": ("soyad", "soyadi", "surname"),
    "skills": ("beceriler", "beceri", "uzmanlik", "skills"),
    "max_jobs": ("enfazlais", "kapasite", "maxis", "maxjobs"),
    "shift_start": ("mesaibaslangici", "mesaibaslangic", "baslangic", "shiftstart"),
    "shift_end": ("mesaibitisi", "mesaibitis", "bitis", "shiftend"),
    "location": ("konum", "koordinat", "location"),
}
# A device row names its owner (who is already registered) and the appliance. The
# make, model and "device" cells together are its name, so none of them is dropped.
_DEVICE_COLUMNS = {
    "customer": (
        "musteri",
        "musteriadi",
        "adsoyad",
        "adisoyadi",
        "ad",
        "unvan",
        "name",
        "customer",
    ),
    "surname": ("soyad", "soyadi", "surname"),
    "phone": ("telefon", "tel", "gsm", "cep", "ceptelefonu", "telefonno", "phone"),
    "address": ("adres", "address"),
    "brand": ("marka", "markamodel", "brand"),
    "model": ("model",),
    "device": ("cihaz", "cihazadi", "device"),
    "skill": ("tur", "turu", "cihazturu", "cihaztipi", "tip", "cinsi", "beceri", "type", "skill"),
    "serial_number": ("serino", "serinumarasi", "serialnumber", "serial"),
    "last_maintenance_on": ("sonbakim", "sonbakimtarihi", "sonservis", "lastmaintenance"),
    "next_due_on": ("sonrakibakim", "sonrakibakimtarihi", "gelecekbakim", "nextmaintenance"),
    "warranty_until": (
        "garantibitis",
        "garantibitisi",
        "garantibitistarihi",
        "garanti",
        "warrantyuntil",
    ),
    "interval_months": ("periyot", "periyotay", "bakimaraligi", "bakimaraligiay", "intervalmonths"),
    "notes": ("not", "notlar", "aciklama", "notes"),
}
_DEVICE_NAME = ("brand", "model", "device")
_DATES = ("warranty_until", "last_maintenance_on", "next_due_on")

_MESSAGES = {
    "missing": "a value is required",
    "too_long": "the text is too long",
    "out_of_range": "the number is out of range",
    "invalid_number": "write a whole number",
    "invalid_time": "write a time like 08:00",
    "invalid_location": "write the location as latitude, longitude, or paste a map link",
    "short_link": "a short map link cannot be read; copy the coordinates instead",
    "phone_mangled": "the spreadsheet turned the number into 9.05E+11; format the column as text",
    "shift_order": "the shift must end after it starts",
    "extra_cells": "more cells than the header has; look for a stray separator",
    "invalid": "this value cannot be used",
    "invalid_date": "write a date like 15.03.2026",
    "invalid_interval": "write the months between visits, 1 to 60",
    "customer_not_found": "no registered customer has this name and phone; add the customer first",
    "customer_ambiguous": "more than one customer matches; add the address to tell them apart",
}
_PYDANTIC_CODES = {
    "missing": "missing",
    "string_too_short": "missing",
    "too_short": "missing",
    "string_too_long": "too_long",
    "greater_than_equal": "out_of_range",
    "less_than_equal": "out_of_range",
    "int_parsing": "invalid_number",
    "int_from_float": "invalid_number",
    "shift_order": "shift_order",
}
# Which column a schema field came from.
_FIELD_COLUMN = {
    "lat": "location",
    "lng": "location",
    "home_lat": "location",
    "home_lng": "location",
}


def match_key(text: str) -> str:
    """For comparing only: case, Turkish letters, spaces and punctuation don't count."""
    folded = unicodedata.normalize("NFKD", text.casefold()).replace("ı", "i")
    return "".join(c for c in folded if c.isalnum())


@dataclass(frozen=True)
class _Row:
    number: int  # as the spreadsheet numbers it: the header is row 1
    cells: dict[str, str]  # by field
    extra: bool


@dataclass(frozen=True)
class _Table:
    headers: dict[str, str]  # field -> the header as the file writes it
    ignored: list[str]
    rows: list[_Row]


def _decode(raw: bytes) -> str:
    if raw.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):  # .xlsx, .xls
        raise ImportRejected("spreadsheet_file", "this is an Excel workbook; save it as CSV first")
    # What Excel writes: UTF-16 for "Unicode text", "CSV UTF-8", else the Turkish
    # Windows code page for plain "CSV".
    utf16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    for encoding in ("utf-16",) if utf16 else ("utf-8-sig", "cp1254"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text
    raise ImportRejected("unreadable_file", "this is not a CSV text file")


def _read(raw: bytes, columns: Mapping[str, tuple[str, ...]], required: Sequence[str]) -> _Table:
    if len(raw) > MAX_BYTES:
        raise ImportRejected("file_too_large", "the file is larger than 1 MB", 413)
    text = _decode(raw)
    first_line = text.split("\n", 1)[0]
    # Turkish Excel separates with ";" (the comma is its decimal mark).
    found = [d for d in ";,\t" if d in first_line]
    delimiter = max(found, key=first_line.count) if found else "\t"
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    try:
        records = [[cell.strip() for cell in record] for record in reader]
    except csv.Error as exc:
        detail = f"line {reader.line_num} cannot be read: {exc}"
        raise ImportRejected("unreadable_file", detail) from exc

    header = records[0] if records else []
    headers: dict[str, str] = {}
    positions: dict[int, str] = {}
    ignored: list[str] = []
    for position, title in enumerate(header):
        key = match_key(title)
        field = next((f for f, names in columns.items() if key in names), None)
        if field is not None and field not in headers:
            headers[field] = title
            positions[position] = field
        elif title:
            ignored.append(title)
    if missing := [f for f in required if f not in headers]:
        detail = f"the file has no column for: {', '.join(missing)}"
        raise ImportRejected("missing_column", detail)

    rows = [
        _Row(
            number,
            {field: record[i] for i, field in positions.items() if i < len(record)},
            any(record[len(header) :]),
        )
        for number, record in enumerate(records[1:], start=2)
        if any(record)
    ]
    if len(rows) > MAX_ROWS:
        raise ImportRejected("too_many_rows", f"more than {MAX_ROWS} rows; split the file")
    return _Table(headers, ignored, rows)


_NUM = r"(-?\d{1,3}(?:\.\d+)?)"
_PAIR = (re.compile(rf"^{_NUM}\s*[,;\s]\s*{_NUM}$"),)
# A map link's coordinates, the most precise kind first.
_IN_LINK = tuple(
    re.compile(pattern)
    for pattern in (
        rf"!3d{_NUM}!4d{_NUM}",  # Google: the pinned place
        rf"[?&](?:q|query|ll|daddr|destination)=(?:loc:)?{_NUM}, ?{_NUM}",
        rf"[?&]mlat={_NUM}&mlon={_NUM}",  # OpenStreetMap marker
        rf"/search/{_NUM}, ?\+?{_NUM}",
        rf"@{_NUM},{_NUM}",  # Google: the view's centre
        rf"#map=\d+(?:\.\d+)?/{_NUM}/{_NUM}",  # OpenStreetMap view
        rf"^geo:{_NUM},{_NUM}",
    )
)


def parse_place(text: str) -> GeoPoint:
    """ "39.92, 32.85", or the coordinates inside a map link. The UI's lib/place.ts
    reads the same forms."""
    text = unquote(text.strip())
    if "goo.gl/" in text:  # the coordinates are only on Google's side
        raise _CellError("short_link")
    link = "://" in text or text.startswith("geo:")
    for pattern in _IN_LINK if link else _PAIR:
        if match := pattern.search(text):
            lat, lng = round(float(match[1]), 5), round(float(match[2]), 5)
            if abs(lat) <= 90 and abs(lng) <= 180:
                return GeoPoint(lat, lng)
            break
    raise _CellError("invalid_location")


_TIME = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?(?::00)?$")


def _parse_time(text: str) -> time:
    if match := _TIME.match(text):
        hour, minute = int(match[1]), int(match[2] or 0)
        if hour < 24 and minute < 60:
            return time(hour, minute)
    raise _CellError("invalid_time")


# Day first, as Turkish Excel writes it, or ISO; a midnight time part is dropped.
_DATE = re.compile(
    r"^(?:(\d{4})-(\d{1,2})-(\d{1,2})|(\d{1,2})[./](\d{1,2})[./](\d{4}|\d{2}))"
    r"(?:[ T]00:00(?::00)?)?$"
)


def _parse_date(text: str) -> date:
    if match := _DATE.match(text):
        if match[1]:
            year, month, day = int(match[1]), int(match[2]), int(match[3])
        else:
            day, month, year = int(match[4]), int(match[5]), int(match[6])
            year += 2000 if year < 100 else 0
        if 2000 <= year < 2100:
            try:
                return date(year, month, day)
            except ValueError:
                pass
    raise _CellError("invalid_date")


def _parse_interval(text: str) -> int:
    if match := re.match(r"^(\d{1,2})(?:\s*ay)?$", text, re.IGNORECASE):
        if 1 <= int(match[1]) <= 60:
            return int(match[1])
    raise _CellError("invalid_interval")


def _full_name(cells: Mapping[str, str], first: str = "name") -> str:
    return " ".join(part for key in (first, "surname") if (part := cells.get(key)))


def _schema_problems(exc: ValidationError) -> list[tuple[str | None, str]]:
    problems: list[tuple[str | None, str]] = []
    for error in exc.errors():
        field = str(error["loc"][0]) if error["loc"] else None
        code = _PYDANTIC_CODES.get(error["type"], "invalid")
        if code == "shift_order":
            field = "shift_end"
        problems.append((_FIELD_COLUMN.get(field, field) if field else None, code))
    return problems


def _row_errors(
    table: _Table, row: _Row, problems: list[tuple[str | None, str]]
) -> list[ImportRowError]:
    return [
        ImportRowError(
            row=row.number,
            column=table.headers.get(field) if field else None,
            code=code,
            message=_MESSAGES[code],
        )
        for field, code in dict.fromkeys(problems)
    ]


def phone_key(phone: str) -> str:
    # The last ten digits: 0532..., +90 532... and 532... are one number.
    return "".join(c for c in phone if c.isdigit())[-10:]


def _identities(name: str, phone: str | None, address: str | None) -> set[tuple[str, str, str]]:
    """What makes two customer rows the same one: the name together with the
    phone number or the address, or the name alone when there is neither."""
    who = match_key(name)
    found = set()
    if phone and (digits := phone_key(phone)):
        found.add((who, "phone", digits))
    if address and (place := match_key(address)):
        found.add((who, "address", place))
    return found or {(who, "name", "")}


def customers_in(raw: bytes, existing: Sequence[Customer]) -> tuple[list[Customer], ImportResult]:
    """The customers to add from a file, and what happened to every other row."""
    table = _read(raw, _CUSTOMER_COLUMNS, ("name",))
    seen = set().union(*(_identities(c.name, c.phone, c.address) for c in existing))
    new: list[Customer] = []
    skipped: list[ImportSkippedRow] = []
    errors: list[ImportRowError] = []
    for row in table.rows:
        cells = row.cells
        problems: list[tuple[str | None, str]] = [(None, "extra_cells")] if row.extra else []
        data: dict[str, Any] = {k: v for k in ("phone", "address", "notes") if (v := cells.get(k))}
        if name := _full_name(cells):
            data["name"] = name
        if re.search(r"\dE\+\d", cells.get("phone", ""), re.IGNORECASE):
            problems.append(("phone", "phone_mangled"))
        if location := cells.get("location"):
            try:
                point = parse_place(location)
                data["lat"], data["lng"] = point.lat, point.lng
            except _CellError as exc:
                problems.append(("location", exc.code))
        try:
            payload = CustomerCreate.model_validate(data)
        except ValidationError as exc:
            problems += _schema_problems(exc)
        if problems:
            errors += _row_errors(table, row, problems)
            continue
        identities = _identities(payload.name, payload.phone, payload.address)
        if identities & seen:
            skipped.append(ImportSkippedRow(row=row.number, name=payload.name))
            continue
        seen |= identities
        new.append(payload.to_domain())
    result = ImportResult(
        added=len(new),
        names=[c.name for c in new[:5]],
        without_location=sum(c.location is None for c in new),
        skipped=skipped,
        errors=errors,
        ignored_columns=table.ignored,
    )
    return new, result


def technicians_in(
    raw: bytes, existing: Sequence[Technician]
) -> tuple[list[Technician], ImportResult]:
    """The technicians to add from a file, and what happened to every other row.
    A skill that differs from one already in use only in case or spacing takes
    that spelling: matching a job to a technician is exact."""
    table = _read(raw, _TECHNICIAN_COLUMNS, ("name", "skills"))
    seen = {match_key(t.name) for t in existing}
    spellings = {match_key(s): s for t in existing for s in sorted(t.skills)}
    new: list[Technician] = []
    skipped: list[ImportSkippedRow] = []
    errors: list[ImportRowError] = []
    for row in table.rows:
        cells = row.cells
        problems: list[tuple[str | None, str]] = [(None, "extra_cells")] if row.extra else []
        written = [s.strip() for s in re.split(r"[,;|/+]", cells.get("skills", "")) if s.strip()]
        data: dict[str, Any] = {
            "skills": list(dict.fromkeys(spellings.setdefault(match_key(s), s) for s in written)),
            "max_jobs": cells.get("max_jobs") or DEFAULT_MAX_JOBS,
        }
        if name := _full_name(cells):
            data["name"] = name
        for key in ("shift_start", "shift_end"):
            if value := cells.get(key):
                try:
                    data[key] = _parse_time(value)
                except _CellError as exc:
                    problems.append((key, exc.code))
        if location := cells.get("location"):
            try:
                point = parse_place(location)
                data["home_lat"], data["home_lng"] = point.lat, point.lng
            except _CellError as exc:
                problems.append(("location", exc.code))
        try:
            payload = TechnicianCreate.model_validate(data)
        except ValidationError as exc:
            problems += _schema_problems(exc)
        if problems:
            errors += _row_errors(table, row, problems)
            continue
        if match_key(payload.name) in seen:
            skipped.append(ImportSkippedRow(row=row.number, name=payload.name))
            continue
        seen.add(match_key(payload.name))
        new.append(payload.to_domain())
    result = ImportResult(
        added=len(new),
        names=[t.name for t in new[:5]],
        without_location=sum(t.home is None for t in new),
        skipped=skipped,
        errors=errors,
        ignored_columns=table.ignored,
    )
    return new, result


class _Owners:
    """Finds the one registered customer a device row means, or says why not."""

    def __init__(self, customers: Sequence[Customer]) -> None:
        self.by_name: dict[str, list[Customer]] = {}
        self.by_phone: dict[str, list[Customer]] = {}
        for customer in customers:
            self.by_name.setdefault(match_key(customer.name), []).append(customer)
            if customer.phone and (digits := phone_key(customer.phone)):
                self.by_phone.setdefault(digits, []).append(customer)

    def find(self, name: str, phone: str, address: str) -> Customer | str:
        """A wrong owner would put the device, and the reminder call, on the wrong
        person: the name must agree with the phone's, and only a record without a
        phone is taken on its name alone when the row has one."""
        who = match_key(name)
        if digits := phone_key(phone):
            found = [
                c for c in self.by_phone.get(digits, []) if match_key(c.name) == who or not who
            ]
            found = found or [c for c in self.by_name.get(who, []) if not c.phone]
        else:
            found = self.by_name.get(who, [])
        if len(found) > 1 and address:  # one owner, several places
            place = match_key(address)
            found = [c for c in found if match_key(c.address or "") == place] or found
        if len(found) == 1:
            return found[0]
        return "customer_ambiguous" if found else "customer_not_found"


def _same_device(a: Device, b: Device) -> bool:
    """One customer's two rows for one appliance: the serial numbers say so, else,
    when either has none, the name and the note."""
    if a.serial_number and b.serial_number:
        return match_key(a.serial_number) == match_key(b.serial_number)
    return (match_key(a.name), match_key(a.notes or "")) == (
        match_key(b.name),
        match_key(b.notes or ""),
    )


def devices_in(
    raw: bytes,
    customers: Sequence[Customer],
    existing: Sequence[Device],
    roster: Sequence[str],
) -> tuple[list[Device], ImportResult]:
    """The devices to add from a file, and what happened to every other row.
    `roster` is the technicians' skills: a skill in another case or spacing takes
    that spelling, and one that no technician has is reported."""
    table = _read(raw, _DEVICE_COLUMNS, ("skill",))
    if not {"customer", "phone"} & table.headers.keys():
        detail = "the file has no column for the customer's name or phone"
        raise ImportRejected("missing_column", detail)
    name_column = next((f for f in _DEVICE_NAME if f in table.headers), None)
    if name_column is None:
        raise ImportRejected("missing_column", "the file has no column for the device")
    owner_column = "customer" if "customer" in table.headers else "phone"
    owners = _Owners(customers)
    owned: dict[UUID, list[Device]] = {}
    for device in existing:
        owned.setdefault(device.customer_id, []).append(device)
    spellings = {match_key(s): s for s in sorted(d.skill for d in existing)}
    spellings |= {match_key(s): s for s in sorted(roster)}  # what jobs are matched on
    new: list[tuple[Device, Customer]] = []
    skipped: list[ImportSkippedRow] = []
    errors: list[ImportRowError] = []
    for row in table.rows:
        cells = row.cells
        problems: list[tuple[str | None, str]] = [(None, "extra_cells")] if row.extra else []
        data: dict[str, Any] = {k: v for k in ("serial_number", "notes") if (v := cells.get(k))}
        if name := " ".join(v for k in _DEVICE_NAME if (v := cells.get(k))):
            data["name"] = name
        if skill := cells.get("skill"):
            data["skill"] = spellings.setdefault(match_key(skill), skill)
        for key in _DATES:
            if value := cells.get(key):
                try:
                    data[key] = _parse_date(value)
                except _CellError as exc:
                    problems.append((key, exc.code))
        if value := cells.get("interval_months"):
            try:
                data["interval_months"] = _parse_interval(value)
            except _CellError as exc:
                problems.append(("interval_months", exc.code))
        owner: Customer | str | None = None
        phone = cells.get("phone", "")
        if re.search(r"\dE\+\d", phone, re.IGNORECASE):
            problems.append(("phone", "phone_mangled"))
        elif not (_full_name(cells, "customer") or phone_key(phone)):
            problems.append((owner_column, "missing"))
        else:
            owner = owners.find(_full_name(cells, "customer"), phone, cells.get("address", ""))
            if isinstance(owner, str):
                problems.append((owner_column, owner))
        try:
            payload = DeviceDetails.model_validate(data)
        except ValidationError as exc:
            problems += [
                (name_column if field == "name" else field, code)
                for field, code in _schema_problems(exc)
            ]
        if problems:
            errors += _row_errors(table, row, problems)
            continue
        assert isinstance(owner, Customer)  # anything else is among the problems
        device = payload.to_domain(owner.id)
        device.plan()
        mine = owned.setdefault(owner.id, [])
        if any(_same_device(device, other) for other in mine):
            skipped.append(ImportSkippedRow(row=row.number, name=f"{owner.name}: {device.label}"))
            continue
        mine.append(device)
        new.append((device, owner))
    known = {match_key(s) for s in roster}
    result = ImportResult(
        added=len(new),
        names=[f"{owner.name}: {device.label}" for device, owner in new[:5]],
        without_location=0,
        skipped=skipped,
        errors=errors,
        ignored_columns=table.ignored,
        without_due_date=sum(device.next_due_on is None for device, _ in new),
        unknown_skills=sorted(
            {d.skill for d, _ in new if known and match_key(d.skill) not in known}
        ),
    )
    return [device for device, _ in new], result
