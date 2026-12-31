"""Customer records, so a returning caller's details are typed once."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from dispatch_engine.domain import UNFINISHED_STATUSES, Customer
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..csv_import import CSV_BODY, customers_in
from ..deps import Repository
from ..pagination import ByName
from ..schemas import CustomerCreate, CustomerListed, CustomerRead, ImportResult, SearchText
from ..security import require_staff

router = APIRouter(prefix="/customers", tags=["customers"], dependencies=[Depends(require_staff)])


async def _locked(repo: RepositoryProtocol, customer_id: UUID) -> Customer:
    customer = await repo.get_customer(customer_id, for_update=True)
    if customer is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="customer not found")
    return customer


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_customer(payload: CustomerCreate, repo: Repository) -> CustomerRead:
    customer = await repo.add_customer(payload.to_domain())
    await repo.commit()
    return CustomerRead.from_domain(customer)


@router.get("")
async def list_customers(
    repo: Repository,
    page: ByName,
    response: Response,
    q: Annotated[
        SearchText,
        Query(description="how words of the name or address begin, or part of the phone number"),
    ] = "",
) -> list[CustomerListed]:
    """By name, each with how many jobs and devices they have. A search does not
    mind capitals, Turkish letters or how a phone number is spaced."""
    found = await repo.list_customers(limit=page.fetch_limit, after=page.after, q=q)
    customers = page.apply(found, response, lambda c: (c.name, c.id))
    tallies = await repo.tally_customers([c.id for c in customers])
    return [CustomerListed.with_tally(c, tallies[c.id]) for c in customers]


@router.post("/import/preview", openapi_extra=CSV_BODY)
async def preview_customer_import(request: Request, repo: Repository) -> ImportResult:
    """What importing this CSV file would add. Writes nothing."""
    _, result = customers_in(await request.body(), await repo.list_customers())
    return result


@router.post("/import", openapi_extra=CSV_BODY)
async def import_customers(request: Request, repo: Repository) -> ImportResult:
    """Add a CSV file's customers in one transaction. Bad rows and rows already
    registered are left out and listed, so the file can be fixed and sent again."""
    raw = await request.body()
    await repo.lock_writes()  # two imports at once must not both add a row
    new, result = customers_in(raw, await repo.list_customers())
    for customer in new:
        await repo.add_customer(customer)
    await repo.commit()
    return result


@router.put("/{customer_id}")
async def update_customer(
    customer_id: UUID, payload: CustomerCreate, repo: Repository
) -> CustomerRead:
    """Replace a customer's details. A new name or phone also reaches their
    unfinished jobs that still carried the old one."""
    customer = await _locked(repo, customer_id)
    jobs = await repo.list_jobs(customer_id=customer_id, status=UNFINISHED_STATUSES)
    for job in customer.revise(payload.to_domain(), jobs):
        await repo.update_job(job)
    await repo.update_customer(customer)
    await repo.commit()
    return CustomerRead.from_domain(customer)


@router.delete("/{customer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_customer(customer_id: UUID, repo: Repository) -> None:
    """Remove a customer with no unfinished work (409 otherwise); past jobs stay."""
    customer = await _locked(repo, customer_id)
    customer.ensure_removable(
        await repo.list_jobs(customer_id=customer_id, status=UNFINISHED_STATUSES)
    )
    await repo.delete_customer(customer)
    await repo.commit()
