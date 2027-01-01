"""The installation's own details: who the service slips are issued by, and how the
firm words its messages to customers."""

from fastapi import APIRouter, Depends

from ..deps import Repository
from ..schemas import CompanySettings, CompanyWrite
from ..security import require_staff

router = APIRouter(prefix="/company", tags=["company"], dependencies=[Depends(require_staff)])


@router.get("")
async def get_company(repo: Repository) -> CompanySettings:
    return CompanySettings.of(await repo.get_company())


@router.put("")
async def save_company(payload: CompanyWrite, repo: Repository) -> CompanySettings:
    company = payload.to_domain()
    await repo.save_company(company)
    await repo.commit()
    return CompanySettings.of(company)
