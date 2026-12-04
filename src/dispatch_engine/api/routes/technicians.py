from fastapi import APIRouter, Depends, Response, status

from ..deps import Repository
from ..pagination import PageParams
from ..schemas import TechnicianCreate, TechnicianRead
from ..security import require_staff

router = APIRouter(
    prefix="/technicians", tags=["technicians"], dependencies=[Depends(require_staff)]
)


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
