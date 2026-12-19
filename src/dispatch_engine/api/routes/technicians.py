from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from dispatch_engine.domain import Job, Technician
from dispatch_engine.infra.accounts import AccountStore
from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..deps import Repository
from ..pagination import PageParams
from ..schemas import TechnicianCreate, TechnicianRead
from ..security import require_staff

router = APIRouter(
    prefix="/technicians", tags=["technicians"], dependencies=[Depends(require_staff)]
)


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
    accounts: AccountStore = request.app.state.account_store
    await accounts.deactivate_technician(technician_id)
