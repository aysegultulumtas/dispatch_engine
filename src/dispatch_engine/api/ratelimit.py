"""Rate limits (see infra/ratelimit.py for the bucket).

- every /v1 route: per caller (an account, or the API key by hash), after
  authentication so only known callers spend tokens;
- sign-in: per client address, much tighter, to slow password guessing.

If Redis is down the request is allowed and a warning is logged (fail-open): the
broker being unavailable already stops batch dispatch, and taking the whole API
down with it would turn one outage into two.
"""

import structlog
from fastapi import HTTPException, Request, status
from redis.exceptions import RedisError

from dispatch_engine.infra.ratelimit import RedisTokenBucket

from .security import CurrentPrincipal

log = structlog.get_logger(__name__)


async def _spend(limiter: RedisTokenBucket, caller: str) -> None:
    try:
        decision = await limiter.take(caller)
    except RedisError as exc:
        log.warning("rate limiter unavailable, allowing request", error=str(exc))
        return
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="rate limit exceeded",
            headers={"Retry-After": str(decision.retry_after)},
        )


async def rate_limit(request: Request, principal: CurrentPrincipal) -> None:
    await _spend(request.app.state.rate_limiter, principal.rate_key)


async def login_rate_limit(request: Request) -> None:
    address = request.client.host if request.client else "unknown"
    await _spend(request.app.state.login_limiter, f"login:{address}")
