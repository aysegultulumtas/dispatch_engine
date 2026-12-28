"""Customers' appliances and the list of those due for periodic maintenance."""

from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from dispatch_engine.domain import Device, local_day
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..deps import Repository
from ..pagination import PageParams
from ..schemas import (
    CustomerRead,
    Day,
    DeviceCreate,
    DeviceDetails,
    DeviceRead,
    MaintenanceItem,
    PlannedVisit,
)
from ..security import require_staff

router = APIRouter(tags=["devices"], dependencies=[Depends(require_staff)])

DUE_SOON = timedelta(days=30)
LIST_LIMIT = 200


async def _locked(repo: RepositoryProtocol, device_id: UUID) -> Device:
    device = await repo.get_device(device_id, for_update=True)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="device not found")
    return device


@router.post("/devices", status_code=status.HTTP_201_CREATED)
async def create_device(payload: DeviceCreate, repo: Repository) -> DeviceRead:
    # Locked, so the customer cannot be removed before the commit.
    if await repo.get_customer(payload.customer_id, for_update=True) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="customer not found")
    device = payload.to_domain(payload.customer_id)
    device.plan()
    await repo.add_device(device)
    await repo.commit()
    return DeviceRead.from_domain(device)


@router.get("/devices")
async def list_devices(
    repo: Repository, page: PageParams, response: Response, customer_id: UUID | None = None
) -> list[DeviceRead]:
    devices = await repo.list_devices(
        limit=page.fetch_limit, after=page.after, customer_id=customer_id
    )
    return [DeviceRead.from_domain(d) for d in page.apply(devices, response)]


@router.put("/devices/{device_id}")
async def update_device(device_id: UUID, payload: DeviceDetails, repo: Repository) -> DeviceRead:
    """Replace a device's details. A new name or serial number also reaches its
    unfinished jobs."""
    device = await _locked(repo, device_id)
    jobs = await repo.list_unfinished_jobs_for_devices([device_id])
    for job in device.revise(payload.to_domain(device.customer_id), jobs):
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
    by: Annotated[
        Day | None, Query(description="due on or before this day; default: 30 days ahead")
    ] = None,
) -> list[MaintenanceItem]:
    """Devices due for periodic maintenance, longest overdue first (at most 200),
    each with its customer and the visit already opened for it, if any."""
    due = await repo.list_due_devices(
        by or local_day(datetime.now(UTC)) + DUE_SOON, limit=LIST_LIMIT
    )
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
