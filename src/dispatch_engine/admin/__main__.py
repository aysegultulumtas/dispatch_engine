"""`python -m dispatch_engine.admin create-account --email ... --name ... --role ...`

Creates a sign-in against the database named by DATABASE_URL. The password is
read from the terminal (never a flag, so it stays out of shell history and
process lists).
"""

import argparse
import asyncio
import getpass
import sys
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.infra.accounts import (
    MIN_PASSWORD,
    Account,
    PostgresAccountStore,
    Role,
    hash_password,
)
from dispatch_engine.infra.db import DATABASE_URL


async def _create(account: Account, password: str) -> None:
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    try:
        store = PostgresAccountStore(async_sessionmaker(engine, expire_on_commit=False))
        await store.add(account, hash_password(password))
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m dispatch_engine.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-account", help="create a sign-in")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--role", required=True, choices=[r.value for r in Role])
    create.add_argument("--technician-id", type=UUID, help="required for --role technician")
    args = parser.parse_args()

    role = Role(args.role)
    if (role is Role.TECHNICIAN) != (args.technician_id is not None):
        sys.exit("--technician-id is required for technicians and only for them")
    password = getpass.getpass("Password: ")
    if len(password) < MIN_PASSWORD:
        sys.exit(f"password must be at least {MIN_PASSWORD} characters")
    if getpass.getpass("Repeat: ") != password:
        sys.exit("passwords do not match")
    account = Account(
        email=args.email.lower(), name=args.name, role=role, technician_id=args.technician_id
    )
    asyncio.run(_create(account, password))
    print(f"created {role.value} {account.email}")


if __name__ == "__main__":
    main()
