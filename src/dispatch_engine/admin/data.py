"""The operator's work on stored personal data: a firm's export when it asks or
leaves, and one customer's records when they ask (KVKK article 11).

These read and write rows, not domain objects: both have to reach what was
removed (soft-deleted) too, which the repository hides.
"""

import csv
import io
import re
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dispatch_engine.api.csv_import import phone_key
from dispatch_engine.domain import OPERATING_TZ, UNFINISHED_STATUSES, JobStatus, match_key
from dispatch_engine.infra.orm import (
    AccountRow,
    CompanyRow,
    CustomerRow,
    DeviceRow,
    JobEventRow,
    JobRow,
    LeaveRow,
    PaymentRow,
    ServiceTypeRow,
    TechnicianRow,
)
from dispatch_engine.infra.postgres import PostgresRepository

# Satış Sonrası Hizmetler Yönetmeliği art. 16: service records are kept three years.
SERVICE_RECORD_RETENTION = timedelta(days=3 * 365)
ERASED_NAME = "Silinen müşteri"
ERASED_TEXT = "Silindi"

_STATUS = {
    "pending": "Bekliyor",
    "assigned": "Atandı",
    "en_route": "Yolda",
    "on_site": "Adreste",
    "completed": "Tamamlandı",
    "cancelled": "İptal",
}
_OUTCOME = {
    "customer_absent": "Müşteri yok",
    "awaiting_parts": "Parça bekliyor",
    "return_visit": "Tekrar gelinecek",
}
_PRIORITY = {"low": "Düşük", "normal": "Normal", "high": "Yüksek", "urgent": "Acil"}
_EVENT = {
    "created": "Oluşturuldu",
    "status_changed": "Durum değişti",
    "rescheduled": "Saati veya teknisyeni değişti",
    "note_added": "Not",
    "edited": "Bilgiler düzenlendi",
    "deleted": "Kaldırıldı",
    "reported": "Servis kaydı",
    "paid": "Ödeme alındı",
    "payment_removed": "Ödeme kaydı silindi",
    "message_opened": "Mesaj açıldı",
}
_METHOD = {"cash": "Nakit", "card": "Kart", "transfer": "Havale/EFT"}
_MESSAGE = {"appointment": "Randevu onayı", "on_the_way": "Yoldayım", "done": "İş bitti"}
_PAYMENT_EVENTS = ("paid", "payment_removed")
# Their note is a code the app wrote, not somebody's words.
_CODED_EVENTS = (*_PAYMENT_EVENTS, "message_opened")
_ROLE = {"admin": "Yönetici", "dispatcher": "Planlamacı", "technician": "Teknisyen"}
_WEEKDAY = "Pazartesi Salı Çarşamba Perşembe Cuma Cumartesi Pazar".split()

# A spreadsheet runs a cell that starts with = + - @ as a formula; phone numbers and
# plain numbers are left as they are. The same rule as the UI's report export.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"\+?[\d ()-]+")


@dataclass(frozen=True)
class PersonRecords:
    customers: list[CustomerRow]
    devices: list[DeviceRow]  # on those cards
    jobs: list[JobRow]
    events: list[JobEventRow]  # of those jobs
    payments: list[PaymentRow] = field(default_factory=list)  # for those jobs

    def written_notes(self) -> list[JobEventRow]:
        """History entries holding somebody's words. A payment's note is only its
        method and amount (the firm's books, which stay), an opened message's which one."""
        return [e for e in self.events if e.note is not None and e.kind not in _CODED_EVENTS]

    def owed_kurus(self) -> int:
        return sum(
            (j.fee_kurus or 0) - j.paid_kurus
            for j in self.jobs
            if j.deleted_at is None and j.status in (JobStatus.ON_SITE, JobStatus.COMPLETED)
        )

    def unfinished(self) -> list[JobRow]:
        return [j for j in self.jobs if j.deleted_at is None and j.status in UNFINISHED_STATUSES]

    def under_retention(self, now: datetime) -> list[JobRow]:
        """Completed visits recent enough that the firm may have to keep them."""
        return [
            j
            for j in self.jobs
            if j.status == JobStatus.COMPLETED
            and (j.completed_at or j.scheduled_start or j.created_at)
            > now - SERVICE_RECORD_RETENTION
        ]


def _cell(value: object) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_START) and not _PLAIN_NUMBER.fullmatch(text):
        return f"'{text}"
    return text


def _csv(header: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    # ";" and a byte-order mark: what a Turkish spreadsheet opens correctly.
    out = io.StringIO()
    out.write("\ufeff")
    writer = csv.writer(out, delimiter=";")
    writer.writerow(header)
    writer.writerows([_cell(v) for v in row] for row in rows)
    return out.getvalue()


def _moment(value: datetime | None) -> str:
    return value.astimezone(OPERATING_TZ).strftime("%Y-%m-%d %H:%M") if value else ""


def _clock(value: time | None) -> str:
    return value.strftime("%H:%M") if value else ""


def _place(lat: float | None, lng: float | None) -> str:
    return f"{lat}, {lng}" if lat is not None and lng is not None else ""


def _yes(value: object) -> str:
    return "evet" if value else ""


def _lira(kurus: int | None) -> str:
    return "" if kurus is None else f"{kurus // 100},{kurus % 100:02d}"


def _event_note(event: JobEventRow) -> str | None:
    """A payment's note is "<method> <kuruş>", a message's its kind (see JobEventKind)."""
    if event.kind == "message_opened":
        return _MESSAGE.get(event.note or "", event.note)
    if event.kind not in _PAYMENT_EVENTS or not event.note:
        return event.note
    method, _, amount = event.note.partition(" ")
    return f"{_METHOD.get(method, method)} {_lira(int(amount))} TL"


async def person_records(
    session: AsyncSession, *, phone: str | None, name: str | None
) -> PersonRecords:
    """Every customer card, device, job and note of the person with this phone number
    and/or name (both given: both must match)."""

    def matches(row_name: str | None, row_phone: str | None) -> bool:
        if phone is not None and phone_key(row_phone or "") != phone_key(phone):
            return False
        return name is None or match_key(row_name or "") == match_key(name)

    customers = [
        c
        for c in (await session.execute(select(CustomerRow))).scalars()
        if matches(c.name, c.phone)
    ]
    cards = {c.id for c in customers}
    devices = [
        d
        for d in (await session.execute(select(DeviceRow).order_by(DeviceRow.created_at))).scalars()
        if d.customer_id in cards
    ]
    # Their card's jobs, plus jobs typed without saving a card.
    jobs = [
        j
        for j in (await session.execute(select(JobRow).order_by(JobRow.created_at))).scalars()
        if j.customer_id in cards or matches(j.customer_name, j.customer_phone)
    ]
    events = (
        await session.execute(
            select(JobEventRow)
            .where(JobEventRow.job_id.in_([j.id for j in jobs]))
            .order_by(JobEventRow.seq)
        )
    ).scalars()
    payments = (
        await session.execute(
            select(PaymentRow)
            .where(PaymentRow.job_id.in_([j.id for j in jobs]))
            .order_by(PaymentRow.created_at)
        )
    ).scalars()
    return PersonRecords(customers, devices, jobs, list(events), list(payments))


async def erase_person(session: AsyncSession, records: PersonRecords) -> None:
    """Anonymize: what identifies them goes, the work done stays as numbers. Also
    the notes in the job history, which is otherwise never rewritten. The caller
    holds lock_writes and commits."""
    now = datetime.now(UTC)
    for customer in records.customers:
        customer.name = ERASED_NAME
        customer.phone = customer.address = customer.notes = None
        customer.lat = customer.lng = None
        customer.deleted_at = customer.deleted_at or now
    for device in records.devices:
        device.name = device.skill  # free text too; the serial number names a household
        device.serial_number = device.notes = device.next_due_on = None
        device.deleted_at = device.deleted_at or now
    for job in records.jobs:
        job.title = job.skill  # free text, often with a name in it
        job.customer_name = job.customer_phone = job.address = job.notes = None
        job.lat = job.lng = None  # a home's coordinates identify it
        job.device = job.device_label = None  # serial numbers point to one household
        if job.work_done is not None:
            job.work_done = ERASED_TEXT  # keeps the report's fee and warranty
    for event in records.written_notes():
        event.note = None
    for payment in records.payments:
        payment.note = None  # the amounts stay: they are the firm's books
    await session.flush()


async def lock(session: AsyncSession) -> None:
    await PostgresRepository(session, actor="operator").lock_writes()


async def export_files(session: AsyncSession, person: PersonRecords | None) -> dict[str, str]:
    """File name -> CSV. Everything stored, or one person's records only."""
    technicians = list(
        (await session.execute(select(TechnicianRow).order_by(TechnicianRow.name))).scalars()
    )
    names = {t.id: t.name for t in technicians}
    if person is None:
        customers = list(
            (await session.execute(select(CustomerRow).order_by(CustomerRow.created_at))).scalars()
        )
        jobs = list((await session.execute(select(JobRow).order_by(JobRow.created_at))).scalars())
        events = list(
            (await session.execute(select(JobEventRow).order_by(JobEventRow.seq))).scalars()
        )
        devices = list(
            (await session.execute(select(DeviceRow).order_by(DeviceRow.created_at))).scalars()
        )
        payments = list(
            (await session.execute(select(PaymentRow).order_by(PaymentRow.created_at))).scalars()
        )
    else:
        customers, jobs, events = person.customers, person.jobs, person.events
        devices, payments = person.devices, person.payments
    titles = {j.id: j.title for j in jobs}
    owners = {c.id: c for c in customers}

    files = {
        "musteriler.csv": _csv(
            ["Ad", "Telefon", "Adres", "Konum", "Not", "Silindi", "Kayıt tarihi"],
            (
                [
                    c.name,
                    c.phone,
                    c.address,
                    _place(c.lat, c.lng),
                    c.notes,
                    _yes(c.deleted_at),
                    _moment(c.created_at),
                ]
                for c in customers
            ),
        ),
        "isler.csv": _csv(
            [
                "İş no",
                "Başlık",
                "Beceri",
                "Durum",
                "Öncelik",
                "Süre (dk)",
                "Pencere başlangıcı",
                "Pencere bitişi",
                "Planlanan başlangıç",
                "Teknisyen",
                "Müşteri",
                "Telefon",
                "Adres",
                "Konum",
                "Not",
                "Silindi",
                "Kayıt tarihi",
                "Yapılan işlem",
                "Cihaz",
                "Garanti",
                "Ücret (TL)",
                "Tamamlanma",
                "Kayıtlı cihaz",
                "Periyodik bakım",
                "Ödenen (TL)",
                "Söylenen ücret (TL)",
                "Sonuç",
                "Parça bekliyor",
                "Takip ettiği iş",
            ],
            (
                [
                    j.id,
                    j.title,
                    j.skill,
                    _STATUS.get(j.status, j.status),
                    _PRIORITY.get(j.priority, j.priority),
                    j.duration_min,
                    _moment(j.window_start),
                    _moment(j.window_end),
                    _moment(j.scheduled_start),
                    names.get(j.technician_id) if j.technician_id else "",
                    j.customer_name,
                    j.customer_phone,
                    j.address,
                    _place(j.lat, j.lng),
                    j.notes,
                    _yes(j.deleted_at),
                    _moment(j.created_at),
                    j.work_done,
                    j.device,
                    _yes(j.under_warranty),
                    _lira(j.fee_kurus),
                    _moment(j.completed_at),
                    j.device_label,
                    _yes(j.maintenance),
                    _lira(j.paid_kurus) if j.fee_kurus else "",
                    _lira(j.quoted_fee_kurus),
                    _OUTCOME.get(j.outcome, j.outcome) if j.outcome else "",
                    _yes(j.awaiting_parts),
                    j.follows_job_id,
                ]
                for j in jobs
            ),
        ),
        "cihazlar.csv": _csv(
            [
                "Müşteri",
                "Telefon",
                "Cihaz",
                "Seri no",
                "Beceri",
                "Garanti bitişi",
                "Bakım aralığı (ay)",
                "Son bakım",
                "Sonraki bakım",
                "Not",
                "Silindi",
            ],
            (
                [
                    owners[d.customer_id].name,
                    owners[d.customer_id].phone,
                    d.name,
                    d.serial_number,
                    d.skill,
                    d.warranty_until,
                    d.interval_months,
                    d.last_maintenance_on,
                    d.next_due_on,
                    d.notes,
                    _yes(d.deleted_at),
                ]
                for d in devices
            ),
        ),
        "odemeler.csv": _csv(
            ["Tarih", "İş no", "İş", "Tutar (TL)", "Yöntem", "Not", "Kaydeden", "Silindi"],
            (
                [
                    p.received_on,
                    p.job_id,
                    titles.get(p.job_id),
                    _lira(p.amount_kurus),
                    _METHOD.get(p.method, p.method),
                    p.note,
                    p.recorded_by,
                    _yes(p.deleted_at),
                ]
                for p in payments
            ),
        ),
        "is-gecmisi.csv": _csv(
            [
                "Tarih",
                "İş no",
                "İş",
                "Olay",
                "Önceki durum",
                "Yeni durum",
                "Teknisyen",
                "Not",
                "Yapan",
            ],
            (
                [
                    _moment(e.created_at),
                    e.job_id,
                    titles.get(e.job_id),
                    _EVENT.get(e.kind, e.kind),
                    _STATUS.get(e.from_status, e.from_status),
                    _STATUS.get(e.to_status, e.to_status),
                    names.get(e.technician_id) if e.technician_id else "",
                    _event_note(e),
                    e.actor,
                ]
                for e in events
            ),
        ),
    }
    if person is None:
        files["teknisyenler.csv"] = _csv(
            [
                "Ad",
                "Beceriler",
                "En fazla iş",
                "Mesai başlangıcı",
                "Mesai bitişi",
                "Mola başlangıcı",
                "Mola bitişi",
                "Haftalık izin",
                "Konum",
                "Çalışıyor",
                "Silindi",
            ],
            (
                [
                    t.name,
                    ", ".join(t.skills),
                    t.max_jobs,
                    _clock(t.shift_start),
                    _clock(t.shift_end),
                    _clock(t.break_start),
                    _clock(t.break_end),
                    ", ".join(_WEEKDAY[day - 1] for day in t.days_off),
                    _place(t.home_lat, t.home_lng),
                    _yes(t.active),
                    _yes(t.deleted_at),
                ]
                for t in technicians
            ),
        )
        leaves = (await session.execute(select(LeaveRow).order_by(LeaveRow.starts_at))).scalars()
        files["izinler.csv"] = _csv(
            ["Teknisyen", "Başlangıç", "Bitiş", "Silindi"],
            (
                [
                    names[leave.technician_id],
                    _moment(leave.starts_at),
                    _moment(leave.ends_at),
                    _yes(leave.deleted_at),
                ]
                for leave in leaves
            ),
        )
        services = (
            await session.execute(select(ServiceTypeRow).order_by(ServiceTypeRow.created_at))
        ).scalars()
        files["hizmet-turleri.csv"] = _csv(
            ["Ad", "Beceri", "Süre (dk)", "Ücret (TL)", "Silindi"],
            (
                [s.name, s.skill, s.duration_min, _lira(s.fee_kurus), _yes(s.deleted_at)]
                for s in services
            ),
        )
        companies = (await session.execute(select(CompanyRow))).scalars()
        files["firma.csv"] = _csv(
            ["Unvan", "Adres", "Telefon", "E-posta", "Fiş altı metni"]
            + [f"Mesaj: {name}" for name in _MESSAGE.values()],
            (
                [c.name, c.address, c.phone, c.email, c.slip_note]
                + [c.messages.get(kind) for kind in _MESSAGE]
                for c in companies
            ),
        )
        accounts = (await session.execute(select(AccountRow).order_by(AccountRow.email))).scalars()
        files["hesaplar.csv"] = _csv(  # never the password hashes
            ["E-posta", "Ad", "Rol", "Teknisyen", "Aktif"],
            (
                [
                    a.email,
                    a.name,
                    _ROLE.get(a.role, a.role),
                    names.get(a.technician_id) if a.technician_id else "",
                    _yes(a.active),
                ]
                for a in accounts
            ),
        )
    return files


def zipped(files: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text.encode("utf-8"))
    return out.getvalue()
