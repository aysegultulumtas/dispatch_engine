"""`python -m dispatch_engine.demo reset [--date YYYY-MM-DD]`: wipe the database
named by DATABASE_URL and load the demo day. Only for a demo or an empty
database: anything else is refused."""

import argparse
import asyncio
import sys
from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from dispatch_engine.infra.db import DATABASE_URL

from .seed import default_day, holds_real_data, reset_demo


async def _reset(day: date) -> None:
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            if await holds_real_data(session):
                sys.exit(
                    "refusing to wipe: this database has data and is not a demo one. "
                    "To start over on purpose, drop the database itself."
                )
            technicians, jobs = await reset_demo(session, day)
    finally:
        await engine.dispose()
    print(f"demo reset for {day}: {technicians} technicians, {jobs} jobs")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m dispatch_engine.demo")
    sub = parser.add_subparsers(dest="command", required=True)
    reset = sub.add_parser("reset", help="wipe all data and load the demo day")
    reset.add_argument(
        "--date",
        type=date.fromisoformat,
        help="demo day (default: today, or tomorrow after 13:00 local time)",
    )
    args = parser.parse_args()
    asyncio.run(_reset(args.date or default_day(datetime.now(UTC))))


if __name__ == "__main__":
    main()
