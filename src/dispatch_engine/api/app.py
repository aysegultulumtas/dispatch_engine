"""Application factory. Wires domain + infra into HTTP; no business logic here."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from dispatch_engine import __version__
from dispatch_engine.domain import DispatchEngine, DomainError
from dispatch_engine.infra.accounts import PostgresAccountStore
from dispatch_engine.infra.db import async_session_maker
from dispatch_engine.infra.db import engine as db_engine
from dispatch_engine.infra.idempotency import PostgresIdempotencyStore
from dispatch_engine.infra.queue import REDIS_URL
from dispatch_engine.infra.ratelimit import RedisTokenBucket
from dispatch_engine.observability import RequestIdMiddleware, configure_logging, configure_tracing

from .csv_import import ImportRejected
from .idempotency import IdempotencyMiddleware
from .ratelimit import rate_limit
from .routes import (
    admin,
    auth,
    company,
    customers,
    devices,
    dispatch_runs,
    events,
    jobs,
    me,
    payments,
    reports,
    service_types,
    technicians,
)
from .schemas import JobInTheWay
from .security import TRUSTED_ORIGINS, expected_api_key

log = structlog.get_logger(__name__)

# Sign-in attempts per client address: a burst of 10, then one more a minute.
LOGIN_BURST = 10
LOGIN_REFILL_PER_MINUTE = 1


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await db_engine.dispose()
    await app.state.rate_limiter.aclose()


def create_app() -> FastAPI:
    if expected_api_key() is None:
        # Fail at boot, not at the first request: an API with no key configured
        # would otherwise be wide open (or, with a default, have a known secret).
        raise RuntimeError("API_KEY environment variable is required")

    configure_logging()
    app = FastAPI(title="Dispatch Engine", version=__version__, lifespan=lifespan)
    configure_tracing(app, db_engine)

    # Middleware order: the last one added runs first (outermost). Request-ID wraps
    # everything so even a CORS preflight or an idempotent replay is correlated.
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(
        CORSMiddleware,
        # Browsers reach the API through the UI's own origin (a proxy), so CORS only
        # matters for tools opened straight against the API during development.
        allow_origins=sorted(TRUSTED_ORIGINS),
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-Next-Cursor", "Retry-After"],
    )
    app.add_middleware(RequestIdMiddleware)

    app.state.engine = DispatchEngine()
    app.state.idempotency_store = PostgresIdempotencyStore(async_session_maker)
    app.state.account_store = PostgresAccountStore(async_session_maker)
    redis = Redis.from_url(REDIS_URL)
    app.state.rate_limiter = RedisTokenBucket(redis)
    app.state.login_limiter = RedisTokenBucket(
        redis, capacity=LOGIN_BURST, refill_per_minute=LOGIN_REFILL_PER_MINUTE
    )

    # Everything that touches data lives under /v1, needs a caller (API key or
    # session) and is rate limited per caller, in that order; sign-in has its own
    # limit. /health, /ready and the docs stay open at the root.
    v1 = APIRouter(prefix="/v1")
    v1.include_router(auth.router)
    data = APIRouter(dependencies=[Depends(rate_limit)])
    data.include_router(technicians.router)
    data.include_router(customers.router)
    data.include_router(devices.router)
    data.include_router(company.router)
    data.include_router(service_types.router)
    data.include_router(jobs.router)
    data.include_router(payments.router)
    data.include_router(reports.router)
    data.include_router(dispatch_runs.router)
    data.include_router(me.router)
    data.include_router(events.router)
    data.include_router(admin.router)
    v1.include_router(data)
    app.include_router(v1)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's own handler echoes the rejected input back, and a NaN or half a
        # surrogate pair cannot be written as JSON: the 422 itself became a 500.
        errors = [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(ImportRejected)
    async def import_rejected_handler(_: Request, exc: ImportRejected) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code, content={"detail": str(exc), "code": exc.code}
        )

    @app.exception_handler(DomainError)
    async def domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
        # Rule violations conflict with current state (409); client typos are 422.
        # `code` is stable and machine-readable; `detail` is for people. `jobs` is there
        # when booked work is what stands in the way, so that it can be found and moved.
        content: dict[str, object] = {"detail": str(exc), "code": exc.code}
        if exc.jobs:
            in_the_way = [JobInTheWay.from_domain(job) for job in exc.jobs]
            content["jobs"] = [job.model_dump(mode="json") for job in in_the_way]
        return JSONResponse(status_code=409, content=content)

    @app.get("/health", tags=["system"])
    async def health() -> dict[str, str]:
        # Liveness: the process is up. Deliberately checks no dependencies, so a
        # database outage does not get this container restarted in a loop.
        return {"status": "ok", "version": __version__}

    @app.get("/ready", tags=["system"])
    async def ready() -> JSONResponse:
        # Readiness: can we actually serve? Any connection failure (refused, auth,
        # timeout) means "not yet"; the orchestrator decides what to do with that.
        # Anyone may ask, so the reason (host names, users) goes to the log only.
        problems: dict[str, str] = {}
        try:
            async with db_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            log.warning("not ready", dependency="database", exc_info=True)
            problems["database"] = "unavailable"

        redis = Redis.from_url(REDIS_URL)
        try:
            await redis.ping()
        except Exception:  # noqa: BLE001
            log.warning("not ready", dependency="redis", exc_info=True)
            problems["redis"] = "unavailable"
        finally:
            await redis.aclose()

        if problems:
            return JSONResponse(status_code=503, content={"status": "unavailable", **problems})
        return JSONResponse(content={"status": "ready"})

    return app


# No module-level `app = create_app()`: the factory reads API_KEY and must fail at
# process start, not on import. Run with `uvicorn dispatch_engine.api.app:create_app --factory`.
