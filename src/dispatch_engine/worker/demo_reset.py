"""Daily reset of a public demo, so every visitor starts from a fresh day.

Checked hourly like the maintenance sweep (an RQ Repeat under a fixed job id):
once a reset time (04:00 and 13:00, operating time) has passed and the demo was
last loaded before it, the demo is loaded again. 13:00 is where the demo day
turns from today to tomorrow (see demo.seed.default_day): without that reset a
visitor in the afternoon would find a day whose arrival windows are mostly gone.
Comparing with the load time rather than matching "the 4 o'clock hour" means a
worker that was down at a reset time, or whose hourly checks drift across the
hour, still resets exactly once.

Nothing happens unless the database already holds the demo dataset (see
demo.seed.demo_loaded_at): a pilot running the same image is never touched.
"""

import asyncio
from datetime import UTC, datetime, time, timedelta

import structlog
from rq import Queue
from rq.repeat import Repeat

from dispatch_engine.demo.seed import NEXT_DAY_FROM, default_day, demo_loaded_at, reset_demo
from dispatch_engine.domain import OPERATING_TZ

from .tasks import worker_sessions

log = structlog.get_logger(__name__)

DEMO_RESET_JOB_ID = "demo-reset"
RESET_TIMES = (time(4), NEXT_DAY_FROM)  # operating time: before the day starts, and at noon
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
    """True when the most recent reset time has passed since the demo was loaded."""
    local = now.astimezone(OPERATING_TZ)
    yesterday = local.date() - timedelta(days=1)
    passed = [
        moment
        for day in (yesterday, local.date())
        for reset_at in RESET_TIMES
        if (moment := datetime.combine(day, reset_at, OPERATING_TZ)) <= local
    ]
    return loaded_at < max(passed)


async def reset_if_due(now: datetime) -> bool:
    async with worker_sessions() as session_maker, session_maker() as session:
        loaded_at = await demo_loaded_at(session)
        if loaded_at is None or not reset_due(now, loaded_at):
            return False
        technicians, jobs = await reset_demo(session, default_day(now))
    log.info("demo reset", technicians=technicians, jobs=jobs)
    return True
