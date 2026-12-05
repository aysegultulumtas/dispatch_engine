"""Rate limits (see infra/ratelimit.py for the bucket).

- every /v1 route: per caller (an account, or the API key by hash), after
  authentication so only known callers spend tokens;
- sign-in: per client address, much tighter, to slow password guessing.

If Redis is down each API process limits on its own until it is back (see
infra/ratelimit.py): never unlimited, never an outage of its own.

The client address is the proxy's view of it: in production uvicorn trusts the
X-Forwarded-For header Caddy sets (FORWARDED_ALLOW_IPS, docker-compose.prod.yml),
otherwise every visitor would share the proxy's single sign-in bucket.
"""

from fastapi import HTTPException, Request, status

from dispatch_engine.infra.ratelimit import RedisTokenBucket

from .security import CurrentPrincipal


async def _spend(limiter: RedisTokenBucket, caller: str) -> None:
    decision = await limiter.take(caller)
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
