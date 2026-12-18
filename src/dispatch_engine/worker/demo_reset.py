"""Daily reset of a public demo, so every visitor starts from a fresh day.

Checked hourly like the maintenance sweep (an RQ Repeat under a fixed job id):
once the day's 04:00 (operating time) has passed and the demo was last loaded
before it, the demo is loaded again. Comparing with the load time rather than
matching "the 4 o'clock hour" means a worker that was down at 04:00, or whose
hourly checks drift across the hour, still resets exactly once.

Nothing happens unless the database already holds the demo dataset (see
demo.seed.demo_loaded_at): a pilot running the same image is never touched.
"""

import asyncio
from datetime import UTC, datetime, time, timedelta

import structlog
from rq import Queue
from rq.repeat import Repeat

from dispatch_engine.demo.seed import default_day, demo_loaded_at, reset_demo
from dispatch_engine.domain import OPERATING_TZ

from .tasks import worker_sessions

log = structlog.get_logger(__name__)

DEMO_RESET_JOB_ID = "demo-reset"
RESET_AT = time(4)  # operating time, before anyone starts the day
CHECK_INTERVAL = timedelta(hours=1)


def schedule_demo_resets(queue: Queue) -> None:
    queue.enqueue(
        run_demo_reset_if_due,
        job_id=DEMO_RESET_JOB_ID,
        repeat=Repeat(times=10**6, interval=int(CHECK_INTERVAL.total_seconds())),
    )


def run_demo_reset_if_due() -> None:
    asyncio.run(reset_if_due(datetime.now(UTC)))


def reset_due(now: datetime, loaded_at: datetime) -> bool:
    """True when the most recent RESET_AT has passed since the demo was loaded."""
    local = now.astimezone(OPERATING_TZ)
    last_reset_time = datetime.combine(local.date(), RESET_AT, OPERATING_TZ)
    if local < last_reset_time:
        last_reset_time -= timedelta(days=1)
    return loaded_at < last_reset_time


async def reset_if_due(now: datetime) -> bool:
    async with worker_sessions() as session_maker, session_maker() as session:
        loaded_at = await demo_loaded_at(session)
        if loaded_at is None or not reset_due(now, loaded_at):
            return False
        technicians, jobs = await reset_demo(session, default_day(now))
    log.info("demo reset", technicians=technicians, jobs=jobs)
    return True
