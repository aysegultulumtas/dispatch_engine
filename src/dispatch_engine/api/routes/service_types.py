"""The firm's service types: what it sells by name, filled into a job when picked.
Every write here looks at the whole list first, so it takes the write lock first."""

from dataclasses import replace
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status

from dispatch_engine.domain import ServiceType, match_key
from dispatch_engine.infra.repository import Repository as RepositoryProtocol
from dispatch_engine.starter_sets import STARTER_SETS

from ..deps import Repository, spellings_in_use
from ..pagination import ByName
from ..schemas import ServiceTypeRead, ServiceTypeWrite, StarterSetRead
from ..security import require_staff

router = APIRouter(
    prefix="/service-types", tags=["service types"], dependencies=[Depends(require_staff)]
)


async def _existing(repo: RepositoryProtocol, service_type_id: UUID) -> ServiceType:
    service = await repo.get_service_type(service_type_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="service type not found")
    return service


@router.get("")
async def list_service_types(
    repo: Repository, page: ByName, response: Response
) -> list[ServiceTypeRead]:
    found = await repo.list_service_types(limit=page.fetch_limit, after=page.after)
    listed = page.apply(found, response, lambda s: (s.name, s.id))
    return [ServiceTypeRead.from_domain(s) for s in listed]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_service_type(payload: ServiceTypeWrite, repo: Repository) -> ServiceTypeRead:
    spellings = await spellings_in_use(repo)
    service = payload.to_domain()
    service.skill = spellings.spell(service.skill)
    service.ensure_new(await repo.list_service_types())
    await repo.add_service_type(service)
    await repo.commit()
    return ServiceTypeRead.from_domain(service)


@router.get("/starter-sets")
async def list_starter_sets() -> list[StarterSetRead]:
    """Ready-made lists by trade, for a firm that has not written its own yet."""
    return [
        StarterSetRead(key=key, name=s.name, services=[x.name for x in s.services])
        for key, s in STARTER_SETS.items()
    ]


@router.post("/starter-sets/{key}", status_code=status.HTTP_201_CREATED)
async def add_starter_set(key: str, repo: Repository) -> list[ServiceTypeRead]:
    """Add a set's service types and return those added: a name that is already there
    stays as the firm has it, its price included."""
    if key not in STARTER_SETS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="starter set not found")
    spellings = await spellings_in_use(repo)
    taken = {match_key(s.name) for s in await repo.list_service_types()}
    added = [s for s in STARTER_SETS[key].services if match_key(s.name) not in taken]
    for service in added:
        service.skill = spellings.spell(service.skill)
        await repo.add_service_type(service)
    await repo.commit()
    return [ServiceTypeRead.from_domain(s) for s in added]


@router.put("/{service_type_id}")
async def update_service_type(
    service_type_id: UUID, payload: ServiceTypeWrite, repo: Repository
) -> ServiceTypeRead:
    """Replace a service type's details. Jobs already opened keep what they were given."""
    spellings = await spellings_in_use(repo)
    current = await _existing(repo, service_type_id)
    service = replace(payload.to_domain(), id=current.id, created_at=current.created_at)
    service.skill = spellings.spell(service.skill)
    service.ensure_new(await repo.list_service_types())
    await repo.update_service_type(service)
    await repo.commit()
    return ServiceTypeRead.from_domain(service)


@router.delete("/{service_type_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_service_type(service_type_id: UUID, repo: Repository) -> None:
    await repo.lock_writes()
    await repo.delete_service_type(await _existing(repo, service_type_id))
    await repo.commit()
