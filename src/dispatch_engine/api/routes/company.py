"""The installation's own details: who the service slips are issued by."""

from fastapi import APIRouter, Depends

from ..deps import Repository
from ..schemas import CompanyRead, CompanyWrite
from ..security import require_staff

router = APIRouter(prefix="/company", tags=["company"], dependencies=[Depends(require_staff)])


@router.get("")
async def get_company(repo: Repository) -> CompanyRead | None:
    company = await repo.get_company()
    return CompanyRead.from_domain(company) if company else None


@router.put("")
async def save_company(payload: CompanyWrite, repo: Repository) -> CompanyRead:
    company = payload.to_domain()
    await repo.save_company(company)
    await repo.commit()
    return CompanyRead.from_domain(company)
