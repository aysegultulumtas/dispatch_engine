from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from dispatch_engine.domain import Job, Technician
from dispatch_engine.infra.accounts import (
    AccountStore,
    EmailTaken,
    hash_password,
    is_shared_demo,
)
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..csv_import import CSV_BODY, technicians_in
from ..deps import Repository
from ..pagination import PageParams
from ..schemas import (
    ImportResult,
    TechnicianCreate,
    TechnicianLoginRead,
    TechnicianLoginSet,
    TechnicianRead,
)
from ..security import require_staff

router = APIRouter(
    prefix="/technicians", tags=["technicians"], dependencies=[Depends(require_staff)]
)


def _accounts(request: Request) -> AccountStore:
    accounts: AccountStore = request.app.state.account_store
    return accounts


async def _existing(repo: RepositoryProtocol, technician_id: UUID) -> Technician:
    technician = await repo.get_technician(technician_id)
    if technician is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="technician not found")
    return technician


async def _locked(repo: RepositoryProtocol, technician_id: UUID) -> tuple[Technician, list[Job]]:
    """The technician, locked for writing, and the work booked on them."""
    technician = await repo.get_technician(technician_id, for_update=True)
    if technician is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="technician not found")
    jobs = await repo.list_jobs_for_technician(technician_id)
    return technician, [j for j in jobs if j.is_open]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_technician(payload: TechnicianCreate, repo: Repository) -> TechnicianRead:
    technician = await repo.add_technician(payload.to_domain())
    await repo.commit()
    return TechnicianRead.from_domain(technician)


@router.get("")
async def list_technicians(
    repo: Repository, page: PageParams, response: Response
) -> list[TechnicianRead]:
    technicians = await repo.list_technicians(limit=page.fetch_limit, after=page.after)
    return [TechnicianRead.from_domain(t) for t in page.apply(technicians, response)]


@router.post("/import/preview", openapi_extra=CSV_BODY)
async def preview_technician_import(request: Request, repo: Repository) -> ImportResult:
    """What importing this CSV file would add. Writes nothing."""
    _, result = technicians_in(await request.body(), await repo.list_technicians())
    return result


@router.post("/import", openapi_extra=CSV_BODY)
async def import_technicians(request: Request, repo: Repository) -> ImportResult:
    """Add a CSV file's technicians in one transaction, without sign-ins. Bad rows
    and names already registered are left out and listed."""
    raw = await request.body()
    await repo.lock_writes()  # two imports at once must not both add a row
    new, result = technicians_in(raw, await repo.list_technicians())
    for technician in new:
        await repo.add_technician(technician)
    await repo.commit()
    return result


@router.put("/{technician_id}")
async def update_technician(
    technician_id: UUID, payload: TechnicianCreate, repo: Repository
) -> TechnicianRead:
    """Replace a technician's details; refused (409) if booked work would break."""
    technician, open_jobs = await _locked(repo, technician_id)
    technician.revise(payload.to_domain(), open_jobs)
    await repo.update_technician(technician)
    await repo.commit()
    return TechnicianRead.from_domain(technician)


@router.delete("/{technician_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_technician(technician_id: UUID, repo: Repository, request: Request) -> None:
    """Remove a technician with nothing booked; their sign-in stops working too."""
    technician, open_jobs = await _locked(repo, technician_id)
    technician.ensure_removable(open_jobs)
    await repo.delete_technician(technician)
    await repo.commit()
    await _accounts(request).deactivate_technician(technician_id)


@router.get("/{technician_id}/login")
async def get_login(technician_id: UUID, repo: Repository, request: Request) -> TechnicianLoginRead:
    await _existing(repo, technician_id)
    return TechnicianLoginRead(email=await _accounts(request).login_email(technician_id))


@router.put("/{technician_id}/login")
async def set_login(
    technician_id: UUID, payload: TechnicianLoginSet, repo: Repository, request: Request
) -> TechnicianLoginRead:
    """Give a technician a sign-in, or set a new one; only ever a technician's account."""
    technician = await _existing(repo, technician_id)
    accounts = _accounts(request)
    current = await accounts.login_email(technician_id)
    if is_shared_demo(payload.email) or (current is not None and is_shared_demo(current)):
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="the demo's shared sign-ins cannot be changed"
        )
    try:
        email = await accounts.set_technician_login(
            technician_id, payload.email, technician.name, hash_password(payload.password)
        )
    except EmailTaken as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="another account already uses this email"
        ) from exc
    return TechnicianLoginRead(email=email)
