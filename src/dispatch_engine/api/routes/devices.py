"""Customers' appliances and the list of those due for periodic maintenance."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from dispatch_engine.domain import Device, Spellings, local_day
from dispatch_engine.infra.repository import Repository as RepositoryProtocol
from dispatch_engine.infra.repository import by_created

from ..csv_import import CSV_BODY, devices_in
from ..deps import Repository, spellings_in_use
from ..pagination import ByDay, PageParams
from ..schemas import (
    CustomerRead,
    Day,
    DeviceCreate,
    DeviceDetails,
    DeviceRead,
    ImportResult,
    MaintenanceItem,
    PlannedVisit,
)
from ..security import require_staff

router = APIRouter(tags=["devices"], dependencies=[Depends(require_staff)])

DUE_SOON = timedelta(days=30)


async def _locked(repo: RepositoryProtocol, device_id: UUID) -> Device:
    device = await repo.get_device(device_id, for_update=True)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="device not found")
    return device


@router.post("/devices", status_code=status.HTTP_201_CREATED)
async def create_device(payload: DeviceCreate, repo: Repository) -> DeviceRead:
    spellings = await spellings_in_use(repo)
    # Locked, so the customer cannot be removed before the commit.
    if await repo.get_customer(payload.customer_id, for_update=True) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="customer not found")
    device = payload.to_domain(payload.customer_id)
    device.skill = spellings.spell(device.skill)
    device.plan()
    await repo.add_device(device)
    await repo.commit()
    return DeviceRead.from_domain(device)


async def _from_file(repo: RepositoryProtocol, raw: bytes) -> tuple[list[Device], ImportResult]:
    roster = [skill for t in await repo.list_technicians() for skill in t.skills]
    spellings = Spellings(await repo.list_skills())
    return devices_in(
        raw, await repo.list_customers(), await repo.list_devices(), roster, spellings
    )


@router.post("/devices/import/preview", openapi_extra=CSV_BODY)
async def preview_device_import(request: Request, repo: Repository) -> ImportResult:
    """What importing this CSV file would add. Writes nothing."""
    _, result = await _from_file(repo, await request.body())
    return result


@router.post("/devices/import", openapi_extra=CSV_BODY)
async def import_devices(request: Request, repo: Repository) -> ImportResult:
    """Add a CSV file's devices to their registered customers in one transaction.
    Bad rows and devices already on record are left out and listed."""
    raw = await request.body()
    # Held to the commit: no second import adds the same rows, and no owner is
    # removed after being matched.
    await repo.lock_writes()
    new, result = await _from_file(repo, raw)
    for device in new:
        await repo.add_device(device)
    await repo.commit()
    return result


@router.get("/devices")
async def list_devices(
    repo: Repository, page: PageParams, response: Response, customer_id: UUID | None = None
) -> list[DeviceRead]:
    devices = await repo.list_devices(
        limit=page.fetch_limit, after=page.after, customer_id=customer_id
    )
    return [DeviceRead.from_domain(d) for d in page.apply(devices, response, by_created)]


@router.put("/devices/{device_id}")
async def update_device(device_id: UUID, payload: DeviceDetails, repo: Repository) -> DeviceRead:
    """Replace a device's details. A new name or serial number also reaches its
    unfinished jobs."""
    spellings = await spellings_in_use(repo)
    device = await _locked(repo, device_id)
    jobs = await repo.list_unfinished_jobs_for_devices([device_id])
    updated = payload.to_domain(device.customer_id)
    updated.skill = spellings.spell(updated.skill)
    for job in device.revise(updated, jobs):
        await repo.update_job(job)
    await repo.update_device(device)
    await repo.commit()
    return DeviceRead.from_domain(device)


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(device_id: UUID, repo: Repository) -> None:
    """Take a device off the books; jobs keep its label."""
    await repo.delete_device(await _locked(repo, device_id))
    await repo.commit()


@router.get("/maintenance")
async def maintenance_list(
    repo: Repository,
    page: ByDay,
    response: Response,
    by: Annotated[
        Day | None, Query(description="due on or before this day; default: 30 days ahead")
    ] = None,
) -> list[MaintenanceItem]:
    """Devices due for periodic maintenance, longest overdue first, each with its
    customer and the visit already opened for it, if any."""
    found = await repo.list_due_devices(
        by or local_day(datetime.now(UTC)) + DUE_SOON, limit=page.fetch_limit, after=page.after
    )
    # Every device in this list has a date: it is what put it there.
    due = page.apply(found, response, lambda item: (cast(date, item[0].next_due_on), item[0].id))
    jobs = await repo.list_unfinished_jobs_for_devices([device.id for device, _ in due])
    planned = {job.device_id: job for job in jobs if job.maintenance}
    return [
        MaintenanceItem(
            device=DeviceRead.from_domain(device),
            customer=CustomerRead.from_domain(customer),
            job=PlannedVisit(id=job.id, status=job.status, scheduled_start=job.scheduled_start)
            if (job := planned.get(device.id))
            else None,
        )
        for device, customer in due
    ]
