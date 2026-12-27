"""Customer records, so a returning caller's details are typed once."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from dispatch_engine.domain import Customer
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..csv_import import CSV_BODY, customers_in
from ..deps import Repository
from ..pagination import PageParams
from ..schemas import CustomerCreate, CustomerRead, ImportResult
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
    repo: Repository, page: PageParams, response: Response
) -> list[CustomerRead]:
    customers = await repo.list_customers(limit=page.fetch_limit, after=page.after)
    return [CustomerRead.from_domain(c) for c in page.apply(customers, response)]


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
    jobs = await repo.list_jobs_for_customer(customer_id)
    for job in customer.revise(payload.to_domain(), jobs):
        await repo.update_job(job)
    await repo.update_customer(customer)
    await repo.commit()
    return CustomerRead.from_domain(customer)


@router.delete("/{customer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_customer(customer_id: UUID, repo: Repository) -> None:
    """Remove a customer with no unfinished work (409 otherwise); past jobs stay."""
    customer = await _locked(repo, customer_id)
    customer.ensure_removable(await repo.list_jobs_for_customer(customer_id))
    await repo.delete_customer(customer)
    await repo.commit()
