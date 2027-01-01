"""The operator commands against a real Postgres (see test_postgres_repository.py for
why it is the dispatch_test database and when these skip)."""

import csv
import io
import os
import sys
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.admin import __main__ as cli
from dispatch_engine.admin.data import (
    ERASED_NAME,
    PersonRecords,
    erase_person,
    export_files,
    person_records,
    zipped,
)
from dispatch_engine.api.csv_import import customers_in
from dispatch_engine.domain import (
    OPERATING_TZ,
    Company,
    Customer,
    Device,
    GeoPoint,
    Job,
    JobStatus,
    Leave,
    MessageKind,
    Payment,
    PaymentMethod,
    ServiceReport,
    ServiceType,
    Technician,
    VisitOutcome,
)
from dispatch_engine.infra.accounts import Account, PostgresAccountStore, Role, hash_password
from dispatch_engine.infra.db import Base
from dispatch_engine.infra.orm import CustomerRow, JobRow
from dispatch_engine.infra.postgres import PostgresRepository

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch_test"
)
AT = datetime.combine(date(2026, 12, 7), time(9), OPERATING_TZ)


@pytest.fixture
async def sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    monkeypatch.setattr(cli, "DATABASE_URL", TEST_DATABASE_URL)
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except OSError as exc:
        await engine.dispose()
        if os.environ.get("CI"):
            pytest.fail(f"Postgres required in CI but unreachable: {exc}")
        pytest.skip(f"Postgres not reachable: {exc}")
    yield async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def seed(sessions: async_sessionmaker[AsyncSession]) -> tuple[Customer, Job, Job]:
    """Ahmet: a card, a finished visit on it and one typed without the card, a note.
    Mehmet: a card and a job of his own, which nothing here may touch."""
    async with sessions() as session:
        repo = PostgresRepository(session, actor="planner@firma.test")
        tech = await repo.add_technician(
            Technician(
                name="Elif",
                max_jobs=5,
                skills=frozenset({"kombi"}),
                break_start=time(12),
                break_end=time(13),
                days_off=frozenset({7}),
            )
        )
        taken_back = Leave(AT + timedelta(days=30), AT + timedelta(days=31))
        for leave in (Leave(AT - timedelta(days=300), AT - timedelta(days=299)), taken_back):
            await repo.add_leave(tech, leave)
        await repo.delete_leave(taken_back)
        ahmet = await repo.add_customer(
            Customer(
                name="Ahmet Yılmaz",
                phone="0532 111 22 33",
                address="Bahçelievler 7. Cadde",
                location=GeoPoint(39.92, 32.82),
                notes="=1+1 kapı şifresi",
            )
        )
        visit = await repo.add_job(
            Job(
                title="Ahmet Bey kombi",
                skill="kombi",
                customer_id=ahmet.id,
                customer_name=ahmet.name,
                customer_phone="+90 532 111 22 33",
                address=ahmet.address,
                location=ahmet.location,
                notes="arka kapı",
                quoted_fee_kurus=110_000,
            )
        )
        device = Device(
            ahmet.id, "Salon kliması", "kombi", serial_number="AH-9090", next_due_on=AT.date()
        )
        await repo.add_device(device)
        visit.use_device(device)
        tech.take(visit, AT, [])
        visit.transition_to(JobStatus.COMPLETED)
        visit.file_report(
            ServiceReport(
                work_done="Ahmet Bey'in kombisi temizlendi",
                device="Baymak seri 4711",
                fee_kurus=125_050,
            )
        )
        await repo.update_job(visit)
        paid = Payment(
            visit.id,
            100_000,
            PaymentMethod.CASH,
            AT.date(),
            "planner@firma.test",
            note="Ahmet Bey'den elden",
        )
        visit.record_payment(paid.amount_kurus)
        await repo.add_payment(visit, paid)
        await repo.save_company(
            Company(
                name="Firma Isı",
                slip_note="Parça: altı ay.",
                messages={MessageKind.DONE: "Bitti {müşteri}"},
            )
        )
        await repo.add_service_type(ServiceType("Kombi bakımı", "kombi", 45, 115_000))
        await repo.add_note(visit, "Ahmet Bey evde yoktu, komşusu 0535 000 00 00")
        await repo.add_message_opened(visit, MessageKind.DONE)
        loose = await repo.add_job(
            Job(
                title="Klima bakımı",
                skill="kombi",
                customer_name="A. Yılmaz",
                customer_phone="5321112233",
            )
        )
        loose.transition_to(JobStatus.CANCELLED)
        await repo.update_job(loose)
        mehmet = await repo.add_customer(Customer(name="Mehmet Kaya", phone="0533 999 88 77"))
        await repo.add_device(Device(mehmet.id, "Mutfak kombisi", "kombi", serial_number="MH-1"))
        other = await repo.add_job(
            Job(title="Mehmet klima", skill="kombi", customer_id=mehmet.id, notes="dokunma")
        )
        await repo.delete_job(other)
        await repo.commit()
    return ahmet, visit, loose


def csv_of(files: dict[str, str], name: str) -> str:
    assert files[name].startswith("\ufeff")  # so a spreadsheet reads the Turkish letters
    return files[name]


async def test_export_holds_everything_stored_and_no_password(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    await PostgresAccountStore(sessions).add(
        Account(email="planner@firma.test", name="Planner", role=Role.DISPATCHER),
        hash_password("a long password"),
    )
    async with sessions() as session:
        files = await export_files(session, None)

    assert set(files) == {
        "musteriler.csv",
        "teknisyenler.csv",
        "isler.csv",
        "is-gecmisi.csv",
        "hesaplar.csv",
        "firma.csv",
        "cihazlar.csv",
        "odemeler.csv",
        "hizmet-turleri.csv",
        "izinler.csv",
    }
    assert "Elif;kombi;5;08:00;17:00;12:00;13:00;Pazar;;evet;" in csv_of(files, "teknisyenler.csv")
    leaves = csv_of(files, "izinler.csv").splitlines()
    assert leaves[1:] == [  # past ones and those taken back as well
        "Elif;2026-02-10 09:00;2026-02-11 09:00;",
        "Elif;2027-01-06 09:00;2027-01-07 09:00;evet",
    ]
    assert "Kombi bakımı;kombi;45;1150,00;" in csv_of(files, "hizmet-turleri.csv")
    assert "Söylenen ücret (TL)" in csv_of(files, "isler.csv")
    assert ";1100,00" in csv_of(files, "isler.csv")
    money = csv_of(files, "odemeler.csv")
    assert "2026-12-07;" in money and ";1000,00;Nakit;Ahmet Bey'den elden;" in money
    assert ";1250,50;Parça" not in money  # fees stay with the jobs
    assert "Ödeme alındı" in csv_of(files, "is-gecmisi.csv")
    assert "Nakit 1000,00 TL" in csv_of(files, "is-gecmisi.csv")
    assert ";1000,00" in csv_of(files, "isler.csv")
    devices = csv_of(files, "cihazlar.csv")
    assert "Ahmet Yılmaz;0532 111 22 33;Salon kliması;AH-9090;kombi;;12;;2026-12-07" in devices
    assert "Salon kliması · AH-9090" in csv_of(files, "isler.csv")
    assert "Baymak seri 4711" in csv_of(files, "isler.csv")
    assert ";1250,50;" in csv_of(files, "isler.csv")
    assert "Firma Isı;;;;Parça: altı ay.;;;Bitti {müşteri}" in csv_of(files, "firma.csv")
    assert "Mesaj açıldı;Tamamlandı;Tamamlandı;Elif;İş bitti;" in csv_of(files, "is-gecmisi.csv")
    customers = csv_of(files, "musteriler.csv")
    assert "'=1+1 kapı şifresi" in customers  # never a formula in the spreadsheet
    assert "0533 999 88 77" in customers
    jobs = csv_of(files, "isler.csv")
    assert "+90 532 111 22 33" in jobs  # a phone number is left as written
    assert "Mehmet klima" in jobs  # removed jobs are still stored, so exported
    assert "Ahmet Bey evde yoktu" in csv_of(files, "is-gecmisi.csv")
    assert "planner@firma.test;Planner;Planlamacı" in csv_of(files, "hesaplar.csv")
    assert "argon2" not in "".join(files.values())

    archive = zipfile.ZipFile(io.BytesIO(zipped(files)))
    assert archive.read("musteriler.csv").decode() == customers
    # The customer file reads back into the app.
    back, _ = customers_in(archive.read("musteriler.csv"), [])
    assert [c.name for c in back] == ["Ahmet Yılmaz", "Mehmet Kaya"]


async def test_one_persons_export_holds_only_theirs(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    async with sessions() as session:
        records = await person_records(session, phone="+905321112233", name=None)
        files = await export_files(session, records)

    assert set(files) == {
        "musteriler.csv",
        "isler.csv",
        "is-gecmisi.csv",
        "cihazlar.csv",
        "odemeler.csv",
    }
    everything = "".join(files.values())
    assert "Ahmet Yılmaz" in everything and "A. Yılmaz" in everything
    assert "Mehmet" not in everything
    assert len(records.jobs) == 2 and len(records.customers) == 1


async def test_erase_leaves_no_trace_of_one_person(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    ahmet, visit, loose = await seed(sessions)
    async with sessions() as session:
        records = await person_records(session, phone="532 111 2233", name=None)
        await erase_person(session, records)
        await session.commit()

    async with sessions() as session:
        left = "".join((await export_files(session, None)).values())
        card = await session.get(CustomerRow, ahmet.id)
        job = await session.get(JobRow, visit.id)

    for trace in ("Ahmet", "Yılmaz", "111 22 33", "1112233", "Bahçelievler", "39.92", "arka kapı"):
        assert trace not in left, trace
    assert "4711" not in left  # the device went, the fee stays in the books
    assert ";1250,50;" in left and "Parça: altı ay." in left
    assert ";1000,00;Nakit;;" in left and "elden" not in left  # the money stays, its note goes
    assert "Nakit 1000,00 TL" in left  # and so does its line in the history
    assert "komşusu" not in left  # the history note went too
    assert "Mesaj açıldı;Tamamlandı;Tamamlandı;Elif;İş bitti;" in left  # which, never the words
    assert "AH-9090" not in left and "Salon" not in left and "MH-1" in left
    assert "Mehmet Kaya" in left and "dokunma" in left  # nobody else's
    assert card is not None and card.name == ERASED_NAME and card.deleted_at is not None
    assert job is not None and job.status == JobStatus.COMPLETED and job.title == "kombi"


async def test_erase_command_lists_first_and_refuses_unfinished_work(
    sessions: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str]
) -> None:
    await seed(sessions)

    await cli._erase("0532 111 22 33", None, confirmed=False)
    printed = capsys.readouterr().out
    assert "Ahmet Yılmaz" in printed and "nothing changed" in printed
    assert "kept three years" in printed  # the visit is recent
    assert "250.50 TL is still owed" in printed

    async with sessions() as session:
        repo = PostgresRepository(session, actor="test")
        await repo.add_job(Job(title="Yeni", skill="kombi", customer_phone="0532 111 22 33"))
        await repo.commit()
    with pytest.raises(SystemExit, match="unfinished"):
        await cli._erase("0532 111 22 33", None, confirmed=True)
    async with sessions() as session:
        records = await person_records(session, phone="05321112233", name=None)
    assert records.customers[0].name == "Ahmet Yılmaz"  # untouched


async def test_erase_command_erases_and_says_what_to_keep(
    sessions: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str]
) -> None:
    ahmet, _, _ = await seed(sessions)

    await cli._erase("0532 111 22 33", "ahmet yılmaz", confirmed=True)

    printed = capsys.readouterr().out
    assert "device: Salon kliması · AH-9090" in printed
    assert f"erased cards: {ahmet.id}; jobs: 1; notes: 1; devices: 1; payments: 1" in printed


async def test_nothing_found_is_an_error(sessions: async_sessionmaker[AsyncSession]) -> None:
    await seed(sessions)
    with pytest.raises(SystemExit, match="nothing found"):
        await cli._erase("0500 000 00 00", None, confirmed=True)


async def test_operator_can_close_and_reopen_a_sign_in(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    store = PostgresAccountStore(sessions)
    account = await store.add(
        Account(email="planner@firma.test", name="Planner", role=Role.DISPATCHER),
        hash_password("first long password"),
    )
    token = await store.open_session(account)

    assert await store.disable("PLANNER@firma.test")
    assert await store.account_for(token) is None
    assert await store.authenticate("planner@firma.test", "first long password") is None
    assert not await store.disable("nobody@firma.test")

    assert await store.reset_password("planner@firma.test", hash_password("second long one"))
    assert await store.authenticate("planner@firma.test", "second long one") is not None
    assert await store.account_for(token) is None  # old sessions stay ended


async def test_operator_reset_leaves_technician_sign_ins_to_the_app(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    store = PostgresAccountStore(sessions)
    async with sessions() as session:
        repo = PostgresRepository(session, actor="test")
        tech = await repo.add_technician(
            Technician(name="Elif", max_jobs=5, skills=frozenset({"kombi"}))
        )
        await repo.commit()
    await store.set_technician_login(tech.id, "elif@firma.test", "Elif", hash_password("x" * 12))

    assert await store.reset_password("elif@firma.test", hash_password("y" * 12)) is None
    assert await store.authenticate("elif@firma.test", "x" * 12) is not None


def test_under_retention_uses_the_visit_date() -> None:
    now = datetime(2027, 3, 1, tzinfo=UTC)
    old = JobRow(status="completed", scheduled_start=now - timedelta(days=4 * 365))
    recent = JobRow(status="completed", scheduled_start=now - timedelta(days=200))

    assert PersonRecords([], [], [old, recent], []).under_retention(now) == [recent]
    # Booked long ago, finished lately: the finishing date counts.
    late = JobRow(
        status="completed",
        scheduled_start=now - timedelta(days=4 * 365),
        completed_at=now - timedelta(days=10),
    )
    assert PersonRecords([], [], [late], []).under_retention(now) == [late]


@pytest.mark.parametrize("name", ["", "  ", "-"])
@pytest.mark.parametrize("command", ["export", "erase-person"])
def test_a_blank_name_is_refused(monkeypatch: pytest.MonkeyPatch, command: str, name: str) -> None:
    # It would match every job typed without a customer name.
    monkeypatch.setattr(sys, "argv", ["admin", command, "--name", name])
    monkeypatch.setattr(cli, "DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    with pytest.raises(SystemExit, match="full name"):
        cli.main()


async def test_an_unfinished_visit_is_exported_and_both_copies_of_its_note_erased(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """What the technician wrote is in that visit's history and on its follow-up."""
    ahmet, _, _ = await seed(sessions)
    async with sessions() as session:
        repo = PostgresRepository(session, actor="elif@firma.test")
        [tech] = await repo.list_technicians()
        visit = await repo.add_job(
            Job("Su damlatıyor", "kombi", customer_id=ahmet.id, notes="arka kapı")
        )
        tech.take(visit, AT + timedelta(hours=4), [])
        note = "Genleşme tankı, Ahmet Bey arayacak"
        follow_up = visit.leave_incomplete(VisitOutcome.AWAITING_PARTS, note)
        await repo.update_job(visit)
        await repo.add_note(visit, note)
        await repo.add_job(follow_up)
        await repo.commit()
        files = await export_files(session, None)

    table = io.StringIO(csv_of(files, "isler.csv").removeprefix("\ufeff"))
    jobs = {row["İş no"]: row for row in csv.DictReader(table, delimiter=";")}
    first, second = jobs[str(visit.id)], jobs[str(follow_up.id)]
    assert (first["Durum"], first["Sonuç"], first["Takip ettiği iş"]) == (
        "Tamamlandı",
        "Parça bekliyor",
        "",
    )
    assert (second["Durum"], second["Sonuç"], second["Parça bekliyor"]) == ("Bekliyor", "", "evet")
    assert (second["Takip ettiği iş"], second["Not"]) == (str(visit.id), f"{note} · arka kapı")

    async with sessions() as session:
        await erase_person(session, await person_records(session, phone="05321112233", name=None))
        await session.commit()
        left = "".join((await export_files(session, None)).values())
    assert "Genleşme" not in left and "arka kapı" not in left
