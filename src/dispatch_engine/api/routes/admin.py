"""Operator actions. Admins only (the machine API key counts as admin)."""

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from dispatch_engine.demo.seed import default_day, demo_loaded_at, reset_demo

from ..deps import get_db_session
from ..security import require_admin

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class DemoReset(BaseModel):
    day: date
    technicians: int
    jobs: int


@router.post("/demo/reset")
async def reset_demo_data(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DemoReset:
    """Reload the demo day. Refused on a database that is not a demo one."""
    if await demo_loaded_at(session) is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="not a demo database; load it once with `python -m dispatch_engine.demo reset`",
        )
    day = default_day(datetime.now(UTC))
    technicians, jobs = await reset_demo(session, day)
    return DemoReset(day=day, technicians=technicians, jobs=jobs)
