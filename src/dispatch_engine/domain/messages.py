"""What a customer is told about their visit, ready to be opened in WhatsApp.

Nothing is sent from here. Somebody opens the message, reads it there and presses
send, so all the history can say is that it was opened. One message at most fits a
job at a time, and the job's status decides which (see message_for).

They inform about a visit already agreed on, and nothing else. A message that
advertises, or greets to be remembered, is a commercial one and needs the customer's
consent first (6563 sayılı Kanun, İYS): no standard text does either.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple
from urllib.parse import quote

from .exceptions import UnknownMessageField
from .explain import legs_of
from .models import Company, Job, JobStatus, MessageKind, Technician
from .scheduling import local_clock, local_day, round_to_slot
from .skills import match_key

# In Turkish, whatever language the office reads the app in: it is the customers' one.
STANDARD_MESSAGES = {
    MessageKind.APPOINTMENT: (
        "Sayın {müşteri},\nServis randevunuz: {gün}, {saat}.\nDeğişiklik için: {telefon}\n{firma}"
    ),
    MessageKind.ON_THE_WAY: (
        "Sayın {müşteri},\nTeknisyenimiz {teknisyen} yola çıktı.\nTahmini varış: {varış}\n{firma}"
    ),
    MessageKind.DONE: (
        "Sayın {müşteri},\n"
        "Servis işleminiz tamamlandı.\n"
        "Ücret: {ücret}\n"
        "Sorunuz olursa: {telefon}\n"
        "{firma}"
    ),
}

# What a {field} in a text may be. Spelled as it comes: {Musteri} is {müşteri}.
MESSAGE_FIELDS = (
    "müşteri",
    "iş",
    "teknisyen",
    "gün",
    "saat",
    "varış",
    "ücret",
    "firma",
    "telefon",
)
_KNOWN = frozenset(match_key(name) for name in MESSAGE_FIELDS)
_FIELD = re.compile(r"\{([^{}]*)\}")

_BY_STATUS = {
    JobStatus.PENDING: MessageKind.APPOINTMENT,
    JobStatus.ASSIGNED: MessageKind.APPOINTMENT,
    JobStatus.EN_ROUTE: MessageKind.ON_THE_WAY,
    JobStatus.COMPLETED: MessageKind.DONE,
}

_MONTHS = "Ocak Şubat Mart Nisan Mayıs Haziran Temmuz Ağustos Eylül Ekim Kasım Aralık".split()
_WEEKDAYS = "Pazartesi Salı Çarşamba Perşembe Cuma Cumartesi Pazar".split()

_ABROAD = re.compile(r"(?:\+|00)(?!90)([1-9][0-9]{7,14})")
_TURKISH = re.compile(r"(?:(?:\+|00)?90)?0?([0-9]{10})")
_NOT_MOBILE = "23489"  # area codes and service numbers; mobiles start with 5


@dataclass(frozen=True)
class CustomerMessage:
    kind: MessageKind
    text: str
    number: str | None  # None: the customer left no number WhatsApp could open

    @property
    def url(self) -> str | None:
        """Opens the chat with the text written in it, not sent."""
        if self.number is None:
            return None
        return f"https://wa.me/{self.number}?text={quote(self.text, safe='')}"


def whatsapp_number(written: str | None) -> str | None:
    """The number as a wa.me link takes it: digits only, the country code first. Without
    one it is Turkish. None for what WhatsApp could not open: half a number, two of
    them, or a Turkish landline."""
    number = re.sub(r"[^0-9+]", "", written or "")
    if abroad := _ABROAD.fullmatch(number):
        return abroad[1]
    turkish = _TURKISH.fullmatch(number)
    if turkish is None or turkish[1][0] in _NOT_MOBILE:
        return None
    return f"90{turkish[1]}"


def own_wording(texts: Mapping[MessageKind, str]) -> dict[MessageKind, str]:
    """What to keep of the texts a firm saved. One left empty, or just as the standard
    has it, goes on following the standard."""
    own = {}
    for kind, text in texts.items():
        tidy = "\n".join(line.rstrip() for line in text.strip().splitlines())
        for name in _FIELD.findall(tidy):
            if match_key(name) not in _KNOWN:
                fields = ", ".join(f"{{{field}}}" for field in MESSAGE_FIELDS)
                raise UnknownMessageField(f"nothing can be written for “{{{name}}}”; use {fields}")
        if tidy and tidy != STANDARD_MESSAGES[kind]:
            own[kind] = tidy
    return own


def _written(text: str, values: Mapping[str, str | None]) -> str:
    """The text with its fields filled in. A line asking for something nobody knows is
    left out whole: better than a customer reading “Tahmini varış: -”."""
    known = {match_key(name): value for name, value in values.items() if value}
    lines = [
        _FIELD.sub(lambda field: known[match_key(field[1])], line)
        for line in text.splitlines()
        if all(match_key(name) in known for name in _FIELD.findall(line))
    ]
    return "\n".join(lines).strip()


class _Appointment(NamedTuple):
    day: str
    hours: str
    over: datetime


def _appointment(job: Job) -> _Appointment | None:
    """The arrival window the customer was promised, else about when the job is booked."""
    window, start = job.window, job.scheduled_start
    if window and local_day(window.start) == local_day(window.end):
        hours = f"{local_clock(window.start)}–{local_clock(window.end)} arası"
        return _Appointment(_day(window.start), hours, window.end)
    if start:
        about = local_clock(round_to_slot(start, up=False))
        return _Appointment(_day(start), f"{about} civarı", start)
    return None


def _day(moment: datetime) -> str:
    day = local_day(moment)
    return f"{day.day} {_MONTHS[day.month - 1]} {_WEEKDAYS[day.weekday()]}"


def _lira(kurus: int) -> str:
    whole, rest = divmod(kurus, 100)
    return f"{whole:,}".replace(",", ".") + (f",{rest:02d}" if rest else "") + " TL"


def _price(job: Job) -> str | None:
    """What the visit cost and what is left to pay, so nobody pays twice; until there has
    been one, the price quoted."""
    if job.report is None:
        quoted = None if job.status is JobStatus.COMPLETED else job.quoted_fee_kurus
        return _lira(quoted) if quoted else None
    fee, owed = job.report.fee_kurus, job.balance_kurus
    if not fee or owed == fee:
        return _lira(fee) if fee else None
    return f"{_lira(fee)} ({f'kalan {_lira(owed)}' if owed else 'ödendi'})"


def expected_arrival(
    job: Job, technician: Technician, that_day: Sequence[Job], left_at: datetime
) -> datetime | None:
    """When a technician who set off at `left_at` gets to the job, to the next five
    minutes. The drive is the one every plan counts: from their job before this one that
    day (`that_day` is all they have on it, this one included), else from home. None when
    either end of it is not on the map, and never before the hours promised."""
    leg = legs_of([technician], {technician.id: that_day}).get(job.id)
    if leg is None or not leg.travel_minutes:  # no longer theirs, or no drive to tell
        return None
    arrival = round_to_slot(left_at + timedelta(minutes=leg.travel_minutes), up=True)
    return max(arrival, job.window.start) if job.window else arrival


def message_for(
    job: Job,
    company: Company | None,
    technician: Technician | None,
    arrival: datetime | None,
    now: datetime,
) -> CustomerMessage | None:
    """What the job's customer can be told now. None when there is nothing to tell: the
    technician is at the door, the job was called off, no appointment lies ahead, or the
    visit ended with the work not done: its follow-up has the next thing to say."""
    kind = _BY_STATUS.get(job.status)
    appointment = _appointment(job)
    if kind is None or job.outcome is not None:
        return None
    if kind is MessageKind.APPOINTMENT and (appointment is None or appointment.over <= now):
        return None
    values = {
        "müşteri": (job.customer_name or "").strip(),
        "iş": job.title,
        "teknisyen": technician.name if technician else None,
        "gün": appointment.day if appointment else None,
        "saat": appointment.hours if appointment else None,
        "varış": local_clock(arrival) if arrival and arrival > now else None,
        "ücret": _price(job),
        "firma": company.name if company else None,
        "telefon": company.phone if company else None,
    }
    own = company.messages.get(kind, "") if company else ""
    text = _written(own, values) or _written(STANDARD_MESSAGES[kind], values)
    return CustomerMessage(kind, text, whatsapp_number(job.customer_phone))
