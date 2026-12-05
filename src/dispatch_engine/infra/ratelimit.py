"""Token bucket in Redis, one bucket per caller, refilled continuously.

The whole check-and-decrement runs as one Lua script so two API processes can
never both spend the last token. Redis' own clock (TIME) is the reference, so
skew between API replicas does not matter. Limits are fixed per bucket: the
API default is 120 requests of burst refilled at 60 per minute; sign-in uses a
far tighter one (see api/app.py).

While Redis is unreachable the same bucket is kept in the process instead
(LocalTokenBucket): each API process then counts on its own, so N processes
allow up to N times the limit. Looser, but still a limit, sign-in guessing
included; failing open would lift it entirely on a public deployment, and
failing closed would turn a broker outage into an API outage.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = structlog.get_logger(__name__)

CAPACITY = 120
REFILL_PER_MINUTE = 60
LOCAL_BUCKETS_BEFORE_PRUNING = 10_000

_TAKE = """
local capacity = tonumber(ARGV[1])
local refill_per_sec = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000

local bucket = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(bucket[1])
local ts = tonumber(bucket[2])
if tokens == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + (now - ts) * refill_per_sec)

local allowed = 0
local retry_after = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry_after = math.ceil((1 - tokens) / refill_per_sec)
end

redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', KEYS[1], math.ceil(capacity / refill_per_sec) + 1)
return {allowed, retry_after}
"""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int  # seconds until one token is back; 0 when allowed


class LocalTokenBucket:
    """The same bucket in this process's memory (the script above, in Python)."""

    def __init__(
        self,
        capacity: int = CAPACITY,
        refill_per_minute: float = REFILL_PER_MINUTE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._capacity = capacity
        self._refill_per_sec = refill_per_minute / 60
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}  # caller -> (tokens, at)

    def take(self, caller: str) -> Decision:
        now = self._clock()
        tokens, at = self._buckets.get(caller, (self._capacity, now))
        tokens = min(self._capacity, tokens + (now - at) * self._refill_per_sec)
        if tokens >= 1:
            tokens -= 1
            decision = Decision(allowed=True, retry_after=0)
        else:
            retry_after = math.ceil((1 - tokens) / self._refill_per_sec)
            decision = Decision(allowed=False, retry_after=retry_after)
        self._buckets[caller] = (tokens, now)
        if len(self._buckets) > LOCAL_BUCKETS_BEFORE_PRUNING:
            self._forget_full(now)
        return decision

    def _forget_full(self, now: float) -> None:
        # A bucket left alone long enough is full again: same as never seen.
        refilled_after = self._capacity / self._refill_per_sec
        self._buckets = {
            caller: (tokens, at)
            for caller, (tokens, at) in self._buckets.items()
            if now - at < refilled_after
        }


class RedisTokenBucket:
    def __init__(
        self, redis: Redis, capacity: int = CAPACITY, refill_per_minute: float = REFILL_PER_MINUTE
    ) -> None:
        self._redis = redis
        self._take = redis.register_script(_TAKE)
        self._capacity = capacity
        self._refill_per_sec = refill_per_minute / 60
        self._fallback = LocalTokenBucket(capacity, refill_per_minute)

    async def take(self, caller: str) -> Decision:
        """Spend one token from `caller`'s bucket, in this process if Redis is down."""
        try:
            allowed, retry_after = await self._take(
                keys=[f"ratelimit:{caller}"], args=[self._capacity, self._refill_per_sec]
            )
        except RedisError as exc:
            log.warning("rate limiter unavailable, limiting in process", error=str(exc))
            return self._fallback.take(caller)
        return Decision(allowed=bool(allowed), retry_after=int(retry_after))

    async def aclose(self) -> None:
        await self._redis.aclose()
