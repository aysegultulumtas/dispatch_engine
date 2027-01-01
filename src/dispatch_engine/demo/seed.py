"""Realistic, reproducible demo data: one working day in Istanbul.

Eight technicians based around the city, forty jobs with arrival windows,
priorities and durations, a handful already booked so the day does not start
empty. Everything is fictional; phone numbers use a +90 000 prefix that cannot
be dialled. Same seed and day, same data.

Demo sign-ins are public on purpose (the login page lists them): one dispatcher
and one per technician. Admin accounts are never created here and survive a
reset; an operator creates them with `python -m dispatch_engine.admin`.
"""

import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from dispatch_engine.domain import (
    OPERATING_TZ,
    Company,
    Customer,
    Device,
    DispatchEngine,
    GeoPoint,
    Job,
    JobStatus,
    NoAvailableTechnician,
    Payment,
    PaymentMethod,
    Priority,
    ServiceReport,
    ServiceType,
    Technician,
    TimeWindow,
    VisitOutcome,
    add_months,
)
from dispatch_engine.infra.accounts import Role, hash_password
from dispatch_engine.infra.orm import (
    AccountRow,
    CompanyRow,
    CustomerRow,
    JobRow,
    ServiceTypeRow,
    TechnicianRow,
)
from dispatch_engine.infra.postgres import PostgresRepository

SEED = 2026
JOB_COUNT = 40
PREBOOKED = 8

DEMO_DISPATCHER_EMAIL = "dispatcher@example.com"
DEMO_DISPATCHER_PASSWORD = "dispatcher-demo"
DEMO_TECHNICIAN_PASSWORD = "technician-demo"

_ASCII = str.maketrans("ıİşŞçÇğĞöÖüÜ", "iIsScCgGoOuU")


def technician_email(name: str) -> str:
    """'Ayşe Arslan' -> 'ayse.arslan@example.com' (RFC 2606 reserved domain)."""
    return f"{name.translate(_ASCII).lower().replace(' ', '.')}@example.com"


@dataclass(frozen=True)
class District:
    name: str
    lat: float
    lng: float
    streets: tuple[str, ...]
    spread: float = 0.0025  # degrees around the anchor; wider only well away from the shore


DISTRICTS = (
    District("Kadıköy", 40.9905, 29.0300, ("Moda Cd.", "Bahariye Cd.", "Söğütlüçeşme Cd.")),
    District("Üsküdar", 41.0240, 29.0200, ("Hakimiyeti Milliye Cd.", "Selmanipak Cd.")),
    District("Ataşehir", 40.9920, 29.1240, ("Atatürk Blv.", "Barbaros Mah. Sk."), 0.006),
    District("Ümraniye", 41.0160, 29.1180, ("Alemdağ Cd.", "Şerifali Sk."), 0.006),
    District("Maltepe", 40.9380, 29.1350, ("Bağdat Cd.", "Cevizli Sk.")),
    District("Beşiktaş", 41.0440, 29.0060, ("Barbaros Blv.", "Ihlamurdere Cd.")),
    District("Şişli", 41.0600, 28.9870, ("Halaskargazi Cd.", "Abide-i Hürriyet Cd."), 0.005),
    District("Kağıthane", 41.0800, 28.9750, ("Cendere Cd.", "Hamidiye Sk."), 0.006),
    District("Bakırköy", 40.9800, 28.8740, ("İstanbul Cd.", "Ebuzziya Cd.")),
    District("Bahçelievler", 41.0010, 28.8610, ("Adnan Kahveci Blv.", "Bahçelievler Sk."), 0.006),
    District("Fatih", 41.0190, 28.9400, ("Fevzi Paşa Cd.", "Kızılelma Cd.")),
    District("Zeytinburnu", 40.9960, 28.9050, ("58. Bulvar", "Beştelsiz Sk.")),
)

TITLES = {
    "hvac": (
        "AC not cooling",
        "Boiler annual service",
        "Combi boiler losing pressure",
        "Radiator not heating",
        "Heat pump inspection",
    ),
    "electrical": (
        "Breaker keeps tripping",
        "Socket replacement",
        "EV charger installation",
        "Kitchen lighting fault",
        "Fuse box inspection",
    ),
    "plumbing": (
        "Leaking kitchen tap",
        "Blocked bathroom drain",
        "Water heater replacement",
        "Toilet cistern repair",
        "Low water pressure",
    ),
    "appliance": (
        "Dishwasher not draining",
        "Washing machine error code",
        "Fridge not cooling",
        "Oven not heating",
        "Dryer making noise",
    ),
}

FIRST_NAMES = ("Deniz", "Can", "Ece", "Burak", "Derya", "Kerem", "Naz", "Onur", "Pelin", "Tolga")
LAST_NAMES = ("Aksoy", "Bulut", "Erdem", "Güneş", "Karaca", "Özkan", "Polat", "Tekin", "Uçar")

# (name, skills, home district, shift start, shift end, max open jobs)
CREW = (
    ("Ahmet Yılmaz", ("hvac", "plumbing"), "Kadıköy", time(8), time(17), 6),
    ("Elif Demir", ("electrical",), "Beşiktaş", time(9), time(18), 6),
    ("Mehmet Kaya", ("hvac",), "Ümraniye", time(8), time(17), 7),
    ("Zeynep Şahin", ("appliance", "electrical"), "Bakırköy", time(8), time(17), 6),
    ("Mustafa Çelik", ("plumbing",), "Şişli", time(8), time(17), 6),
    ("Ayşe Arslan", ("hvac", "appliance"), "Ataşehir", time(8, 30), time(17, 30), 6),
    ("Emre Doğan", ("electrical", "plumbing"), "Bahçelievler", time(7, 30), time(16, 30), 6),
    ("Selin Aydın", ("appliance",), "Üsküdar", time(10), time(19), 5),
)

PRIORITY_MIX = (
    [Priority.URGENT] * 3 + [Priority.HIGH] * 8 + [Priority.NORMAL] * 22 + [Priority.LOW] * 7
)


# Appliances beyond those the day's boiler visits are for: (name, days from the
# demo day until maintenance is due). Some late, some within a month, one further out.
EXTRA_DEVICES = (
    ("Vaillant ecoTEC boiler", -40),
    ("Daikin split AC", -12),
    ("Baymak combi boiler", -3),
    ("Mitsubishi split AC", 4),
    ("Bosch combi boiler", 11),
    ("Arçelik split AC", 19),
    ("Demirdöküm combi boiler", 27),
    ("Buderus boiler", 75),
)


def _near(rng: random.Random, district: District) -> GeoPoint:
    # Around a point chosen inland (±250-650 m), so pins stay on land.
    return GeoPoint(
        round(district.lat + rng.uniform(-district.spread, district.spread), 5),
        round(district.lng + rng.uniform(-district.spread, district.spread), 5),
    )


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), OPERATING_TZ)


def build_demo(day: date, seed: int = SEED) -> tuple[list[Technician], list[Job]]:
    """The demo crew and the day's jobs, all pending; deterministic per (day, seed)."""
    rng = random.Random(seed)
    by_name = {d.name: d for d in DISTRICTS}
    technicians = [
        Technician(
            name=name,
            max_jobs=max_jobs,
            skills=frozenset(skills),
            home=_near(rng, by_name[home]),
            shift_start=start,
            shift_end=end,
        )
        for name, skills, home, start, end, max_jobs in CREW
    ]

    priorities = PRIORITY_MIX.copy()
    rng.shuffle(priorities)
    jobs = []
    for i in range(JOB_COUNT):
        skill = rng.choice(tuple(TITLES))
        district = rng.choice(DISTRICTS)
        if rng.random() < 0.2:
            window = TimeWindow(_at(day, 8), _at(day, 17))  # "any time today"
        else:
            opens = rng.randint(8, 15)
            window = TimeWindow(_at(day, opens), _at(day, min(opens + rng.choice((2, 3)), 17)))
        jobs.append(
            Job(
                title=rng.choice(TITLES[skill]),
                skill=skill,
                priority=priorities[i],
                duration_min=rng.choice((30, 45, 60, 60, 90, 120)),
                window=window,
                location=_near(rng, district),
                address=f"{rng.choice(district.streets)} No:{rng.randint(1, 180)}, "
                f"{district.name}, İstanbul",
                customer_name=f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}",
                customer_phone=f"+90 000 {rng.randint(500, 599)} {rng.randint(10, 99)} "
                f"{rng.randint(10, 99)}",
                notes=rng.choice((None, None, "Call 15 min before arrival", "Gate code 4512")),
            )
        )
    return technicians, jobs


def demo_customers(jobs: list[Job]) -> list[Customer]:
    """One record per name among the day's jobs, and each job linked to it. A name
    that comes up again is the same person with another address, one phone."""
    by_name: dict[str, Customer] = {}
    for job in jobs:
        assert job.customer_name is not None
        customer = by_name.setdefault(
            job.customer_name,
            Customer(
                name=job.customer_name,
                phone=job.customer_phone,
                address=job.address,
                location=job.location,
            ),
        )
        job.customer_id, job.customer_phone = customer.id, customer.phone
    return list(by_name.values())


def demo_devices(day: date, customers: list[Customer], jobs: list[Job]) -> list[Device]:
    """A boiler for each annual-service visit of the day (linked to it, due today),
    then a few more so the maintenance list has something to show."""
    devices: dict[UUID, Device] = {}

    def add(customer_id: UUID, name: str, due: date) -> Device:
        device = Device(
            customer_id,
            name,
            "hvac",
            serial_number=f"DEMO-{1001 + len(devices)}",
            last_maintenance_on=add_months(due, -12),
            next_due_on=due,
        )
        devices[customer_id] = device
        return device

    for job in jobs:
        if job.title == "Boiler annual service" and job.customer_id is not None:
            boiler = devices.get(job.customer_id) or add(job.customer_id, "Combi boiler", day)
            job.use_device(boiler)
            job.maintenance = True
    others = [c for c in customers if c.id not in devices]
    for customer, (name, days) in zip(others[1::2], EXTRA_DEVICES, strict=False):
        add(customer.id, name, day + timedelta(days=days))
    return list(devices.values())


# What the demo's office picks from: (name, skill, minutes, fee in kuruş). Made-up prices.
SERVICES = (
    ("Boiler annual service", "hvac", 45, 120_000),
    ("Heating fault", "hvac", 60, 85_000),
    ("AC service", "hvac", 45, 95_000),
    ("Electrical fault", "electrical", 60, 90_000),
    ("EV charger installation", "electrical", 120, None),
    ("Plumbing repair", "plumbing", 60, 95_000),
    ("Water heater replacement", "plumbing", 120, None),
    ("Appliance repair", "appliance", 60, 90_000),
)


def demo_service_types() -> list[ServiceType]:
    return [ServiceType(*service) for service in SERVICES]


# Visits of the past two weeks: (days before the demo day, fee, paid, method).
# Some of the money is still out, so the collections page has work on it.
HISTORY = (
    (12, 150_000, 150_000, PaymentMethod.CASH),
    (9, 85_000, 0, PaymentMethod.CASH),
    (6, 240_000, 100_000, PaymentMethod.CARD),
    (4, 120_000, 120_000, PaymentMethod.TRANSFER),
    (2, 95_000, 0, PaymentMethod.CASH),
    (1, 180_000, 180_000, PaymentMethod.CARD),
)
WORK_DONE = "Fault found and fixed; tested with the customer."


def demo_history(
    day: date, technicians: list[Technician], jobs: list[Job]
) -> list[tuple[Job, Payment | None]]:
    """Finished visits of the past days, at the homes of some of the day's
    customers, each with its fee and whatever has come in of it."""
    history = []
    homes = jobs[PREBOOKED : PREBOOKED + len(HISTORY)]
    work = jobs[PREBOOKED + len(HISTORY) : PREBOOKED + 2 * len(HISTORY)]
    for n, (past, home, done) in enumerate(zip(HISTORY, homes, work, strict=True)):
        ago, fee, paid, method = past
        able = [t for t in technicians if done.skill in t.skills]
        technician = able[n % len(able)]  # not all of them by the same person
        visit = Job(
            title=done.title,
            skill=done.skill,
            duration_min=done.duration_min,
            address=home.address,
            location=home.location,
            customer_id=home.customer_id,
            customer_name=home.customer_name,
            customer_phone=home.customer_phone,
        )
        start = _at(day - timedelta(days=ago), 10)
        visit.assign_to(technician.id, start)
        visit.transition_to(JobStatus.COMPLETED)
        visit.completed_at = start + timedelta(minutes=visit.duration_min)
        visit.file_report(ServiceReport(work_done=WORK_DONE, fee_kurus=fee))
        payment = None
        if paid:
            visit.record_payment(paid)
            email = technician_email(technician.name)
            payment = Payment(visit.id, paid, method, start.date(), recorded_by=email)
        history.append((visit, payment))
    return history


# Three days ago a part was missing: (title, skill, minutes, what the technician wrote).
UNFINISHED = ("Boiler does not ignite", "hvac", 60, "Control board for a Baymak 24 kW")


def demo_unfinished(day: date, technicians: list[Technician], jobs: list[Job]) -> tuple[Job, Job]:
    """A visit that could not finish the work, and its follow-up in the queue. Not among
    the day's jobs: nothing is planned for it until somebody says the part is here."""
    title, skill, minutes, part = UNFINISHED
    home = jobs[PREBOOKED + 2 * len(HISTORY)]
    visit = Job(
        title=title,
        skill=skill,
        duration_min=minutes,
        address=home.address,
        location=home.location,
        customer_id=home.customer_id,
        customer_name=home.customer_name,
        customer_phone=home.customer_phone,
    )
    start = _at(day - timedelta(days=3), 14)
    visit.assign_to(next(t.id for t in technicians if skill in t.skills), start)
    follow_up = visit.leave_incomplete(VisitOutcome.AWAITING_PARTS, part)
    visit.completed_at = follow_up.created_at = start + visit.duration
    return visit, follow_up


_WIPE = (
    "DELETE FROM sessions",
    "DELETE FROM users WHERE role <> 'admin'",
    "DELETE FROM job_events",
    "DELETE FROM payments",
    "DELETE FROM jobs",
    "DELETE FROM devices",
    "DELETE FROM customers",
    "DELETE FROM technician_leaves",
    "DELETE FROM technicians",
    "DELETE FROM dispatch_runs",
    "DELETE FROM idempotency_keys",
    "DELETE FROM company",
    "DELETE FROM service_types",
)

# Fictional: whatever a visitor typed over it is gone at the next reset.
DEMO_COMPANY = Company(
    name="Demo Klima & Kombi Servisi",
    address="Kadıköy, İstanbul",
    phone="0216 000 00 00",
    slip_note="Demo fişidir; gerçek bir servis belgesi değildir.",
)


async def reset_demo(session: AsyncSession, day: date) -> tuple[int, int]:
    """Wipe all operational data (admins excepted) and load the demo day, with a
    few visits behind it. Returns (technicians, the day's jobs)."""
    repo = PostgresRepository(session, actor="demo")
    await repo.lock_writes()  # before the wipe takes its row locks
    for statement in _WIPE:
        await session.execute(text(statement))
    technicians, jobs = build_demo(day)
    await repo.save_company(DEMO_COMPANY)
    for service in demo_service_types():
        await repo.add_service_type(service)
    for technician in technicians:
        await repo.add_technician(technician)
    customers = demo_customers(jobs)
    for customer in customers:
        await repo.add_customer(customer)
    for device in demo_devices(day, customers, jobs):
        await repo.add_device(device)
    for job in jobs:
        await repo.add_job(job)
    for visit, payment in demo_history(day, technicians, jobs):
        await repo.add_job(visit)
        if payment:
            await repo.add_payment(visit, payment)
    for job in demo_unfinished(day, technicians, jobs):
        await repo.add_job(job)

    dispatcher_hash = hash_password(DEMO_DISPATCHER_PASSWORD)
    technician_hash = hash_password(DEMO_TECHNICIAN_PASSWORD)
    session.add(
        AccountRow(
            email=DEMO_DISPATCHER_EMAIL,
            name="Demo Dispatcher",
            password_hash=dispatcher_hash,
            role=Role.DISPATCHER.value,
        )
    )
    for technician in technicians:
        session.add(
            AccountRow(
                email=technician_email(technician.name),
                name=technician.name,
                password_hash=technician_hash,
                role=Role.TECHNICIAN.value,
                technician_id=technician.id,
            )
        )

    # Book a few by hand-style greedy dispatch so the day does not open empty.
    engine = DispatchEngine()
    booked: dict[UUID, list[Job]] = {t.id: [] for t in technicians}
    for job in jobs[:PREBOOKED]:
        try:
            chosen = engine.dispatch(job, technicians, booked, not_before=_at(day, 6))
        except NoAvailableTechnician:
            continue
        booked[chosen.id].append(job)
        await repo.update_job(job)

    await repo.commit()
    return len(technicians), len(jobs)


async def demo_loaded_at(session: AsyncSession) -> datetime | None:
    """When the demo was last loaded, or None if this is not a demo database.

    The interlock for every automatic or remote reset: the same image runs a
    pilot, and a pilot's database never has the demo dispatcher account.
    """
    found = await session.execute(
        select(AccountRow.created_at).where(AccountRow.email == DEMO_DISPATCHER_EMAIL)
    )
    return found.scalar_one_or_none()


async def holds_real_data(session: AsyncSession) -> bool:
    """Whether a reset would destroy something: the database is not a demo, yet
    not empty either. An admin alone counts, or a fresh pilot could be given the
    demo's public sign-ins and then be wiped twice a day."""
    if await demo_loaded_at(session) is not None:
        return False
    for row in (AccountRow, TechnicianRow, CustomerRow, JobRow, CompanyRow, ServiceTypeRow):
        if await session.scalar(select(row.id).limit(1)) is not None:
            return True
    return False


NEXT_DAY_FROM = time(13)  # operating time; also when the public demo is reloaded


def default_day(now: datetime) -> date:
    """Today until early afternoon, then tomorrow: the demo day always has work ahead."""
    local = now.astimezone(OPERATING_TZ)
    return local.date() if local.time() < NEXT_DAY_FROM else local.date() + timedelta(days=1)
