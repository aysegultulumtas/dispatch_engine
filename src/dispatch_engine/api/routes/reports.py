"""The office's report of a period, counted where the jobs are stored."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from dispatch_engine.domain import ReportRow, Span, local_day

from ..deps import Repository
from ..schemas import FirstDay, JobReportRead, LastDay, ReportRowRead
from ..security import require_staff

router = APIRouter(prefix="/reports", tags=["reports"], dependencies=[Depends(require_staff)])


@router.get("")
async def job_report(
    repo: Repository,
    days: Annotated[
        int | None,
        Query(
            ge=1,
            le=366,
            description="so many days, ending today or on the latest day with work; default: all",
        ),
    ] = None,
) -> JobReportRead:
    """Totals, and the same by technician, by skill and for the busiest customers."""
    return JobReportRead.from_domain(await repo.job_report(days, local_day(datetime.now(UTC))))


@router.get("/jobs", response_model=list[ReportRowRead])
async def report_jobs(
    repo: Repository, first: FirstDay = None, last: LastDay = None
) -> list[ReportRow]:
    """The jobs behind a report, for a spreadsheet: all of them in one answer."""
    return await repo.list_report_rows(Span(first, last))
