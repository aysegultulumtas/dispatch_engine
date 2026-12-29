"""Operator commands, run against the database named by DATABASE_URL:

    create-account --email ... --name ... --role admin|dispatcher|technician
    reset-password --email ...        a dispatcher or admin who forgot theirs
    disable-account --email ...       someone who left
    export [--phone ...] [--name ...] CSV files in a zip on stdout: everything,
                                      or one person's records
    erase-person --phone ... [--name ...] [--yes]
                                      anonymize one customer's records

Passwords are read from the terminal (never a flag, so they stay out of shell
history and process lists).
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.api.csv_import import match_key, phone_key
from dispatch_engine.domain import OPERATING_TZ
from dispatch_engine.infra.accounts import (
    MIN_PASSWORD,
    Account,
    PostgresAccountStore,
    Role,
    hash_password,
)
from dispatch_engine.infra.db import DATABASE_URL

from .data import PersonRecords, erase_person, export_files, lock, person_records, zipped


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool, hide_parameters=True)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def _new_password() -> str:
    password = getpass.getpass("Password: ")
    if len(password) < MIN_PASSWORD:
        sys.exit(f"password must be at least {MIN_PASSWORD} characters")
    if getpass.getpass("Repeat: ") != password:
        sys.exit("passwords do not match")
    return password


async def _create(account: Account, password: str) -> None:
    async with _database() as sessions:
        await PostgresAccountStore(sessions).add(account, hash_password(password))


async def _reset_password(email: str, password: str) -> None:
    async with _database() as sessions:
        account = await PostgresAccountStore(sessions).reset_password(
            email, hash_password(password)
        )
    if account is None:
        sys.exit(f"no dispatcher or admin account {email}")
    print(f"new password set for {account.email}; every session of theirs has ended")


async def _disable(email: str) -> None:
    async with _database() as sessions:
        found = await PostgresAccountStore(sessions).disable(email)
    if not found:
        sys.exit(f"no account {email}")
    print(f"disabled {email.lower()}; every session of theirs has ended")


async def _export(phone: str | None, name: str | None) -> None:
    async with _database() as sessions, sessions() as session:
        person = None
        if phone is not None or name is not None:
            person = await person_records(session, phone=phone, name=name)
            if not person.customers and not person.jobs:
                sys.exit("nothing found for this person")
        files = await export_files(session, person)
    sys.stdout.buffer.write(zipped(files))
    counts = ", ".join(f"{f}: {max(t.count(chr(10)) - 1, 0)}" for f, t in files.items())
    print(f"exported (lines per file, roughly the records) {counts}", file=sys.stderr)


def _describe(records: PersonRecords) -> None:
    for customer in records.customers:
        print(f"customer card: {customer.name} | {customer.phone} | {customer.address}")
    for device in records.devices:
        label = " · ".join(filter(None, (device.name, device.serial_number)))
        print(f"device: {label}")
    for job in records.jobs:
        when = (job.scheduled_start or job.created_at).astimezone(OPERATING_TZ)
        print(f"job {when:%Y-%m-%d} {job.status}: {job.title} | {job.customer_name}")
    print(f"notes in the job history: {len(records.written_notes())}")
    print(f"payments on those jobs: {len(records.payments)}")


async def _erase(phone: str | None, name: str | None, confirmed: bool) -> None:
    async with _database() as sessions, sessions() as session:
        if confirmed:
            await lock(session)  # nobody rewrites these records while they are erased
        records = await person_records(session, phone=phone, name=name)
        if not records.customers and not records.jobs:
            sys.exit("nothing found for this person")
        _describe(records)
        if unfinished := records.unfinished():
            sys.exit(f"{len(unfinished)} unfinished job(s): finish, cancel or remove them first")
        now = datetime.now(UTC)
        if recent := records.under_retention(now):
            print(
                f"WARNING: {len(recent)} completed visit(s) from the last three years. Service "
                "records must be kept three years (Satış Sonrası Hizmetler Yönetmeliği art. 16): "
                "erase only if the firm keeps them elsewhere."
            )
        if owed := records.owed_kurus():
            print(
                f"WARNING: {owed / 100:.2f} TL is still owed. After erasing, who owes it is gone."
            )
        if not confirmed:
            print("nothing changed; run again with --yes to erase")
            return
        cards = ", ".join(str(c.id) for c in records.customers) or "none"
        notes = len(records.written_notes())
        await erase_person(session, records)
        await session.commit()
    print(
        "keep this line with the request (three years at least): "
        f"{now.astimezone(OPERATING_TZ):%Y-%m-%d %H:%M} erased cards: {cards}; "
        f"jobs: {len(records.jobs)}; notes: {notes}; devices: {len(records.devices)}; "
        f"payments: {len(records.payments)}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m dispatch_engine.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-account", help="create a sign-in")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--role", required=True, choices=[r.value for r in Role])
    create.add_argument("--technician-id", type=UUID, help="required for --role technician")
    for command, help_text in (
        ("reset-password", "set a dispatcher's or admin's new password"),
        ("disable-account", "close an account"),
    ):
        sub.add_parser(command, help=help_text).add_argument("--email", required=True)
    export = sub.add_parser("export", help="CSV files in a zip on stdout")
    erase = sub.add_parser("erase-person", help="anonymize one customer's records")
    erase.add_argument("--yes", action="store_true", help="erase; without it only list")
    for command_parser in (export, erase):
        command_parser.add_argument("--phone")
        command_parser.add_argument("--name", help="full name, as written")
    args = parser.parse_args()

    if args.command in ("export", "erase-person"):
        if args.phone is not None and len(phone_key(args.phone)) < 7:
            sys.exit("give the whole phone number")
        if args.name is not None and not match_key(args.name):
            sys.exit("give the full name")  # a blank one matches every nameless job
        if args.command == "erase-person" and args.phone is None and args.name is None:
            sys.exit("give --phone and/or --name")

    if args.command == "create-account":
        role = Role(args.role)
        if (role is Role.TECHNICIAN) != (args.technician_id is not None):
            sys.exit("--technician-id is required for technicians and only for them")
        account = Account(
            email=args.email.lower(), name=args.name, role=role, technician_id=args.technician_id
        )
        asyncio.run(_create(account, _new_password()))
        print(f"created {role.value} {account.email}")
    elif args.command == "reset-password":
        asyncio.run(_reset_password(args.email, _new_password()))
    elif args.command == "disable-account":
        asyncio.run(_disable(args.email))
    elif args.command == "export":
        if sys.stdout.isatty():
            sys.exit("this writes a zip file: redirect it, e.g. ... export > export.zip")
        asyncio.run(_export(args.phone, args.name))
    else:
        asyncio.run(_erase(args.phone, args.name, args.yes))


if __name__ == "__main__":
    main()
