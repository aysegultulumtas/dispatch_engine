"""Idempotency-Key middleware (Stripe pattern).

A middleware rather than a dependency because the value being cached is the
*response*, which a dependency never sees. The header is optional; without it
nothing changes. Storage lives in infra (see infra/idempotency.py) and is held
on app.state so tests can swap in the in-memory implementation.

A stored response is a person's data, so the caller is authenticated *before*
anything is looked up or replayed, and the key is scoped to that caller: the
same header value from two people is two requests, and a caller who is not
signed in (or whose session was revoked) gets the 401, never a replay.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from dispatch_engine.api.security import SESSION_COOKIE, current_principal
from dispatch_engine.infra.idempotency import IdempotencyStore

# Every write under /v1: creates (a retried POST must not create twice), field
# steps (a retried "en route" must replay, not answer 409), notes. Sign-in and
# sign-out are left out: their responses carry cookies, not data to replay.


def is_covered(path: str) -> bool:
    return path.startswith("/v1/") and not path.startswith("/v1/auth/")


HEADER = "Idempotency-Key"


def scoped_key(caller: str, key: str) -> str:
    """The stored key: the caller and the client's header value, hashed, so that
    one person's key is not another's and a long header cannot overflow the
    column. `caller` is Principal.rate_key: a digest of the API key or the
    account id, never a secret."""
    return hashlib.sha256(f"{caller}\0{key}".encode()).hexdigest()


class IdempotencyMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        key = request.headers.get(HEADER)
        if key is None or request.method != "POST" or not is_covered(request.url.path):
            return await call_next(request)

        try:
            principal = await current_principal(
                request, request.headers.get("X-API-Key"), request.cookies.get(SESSION_COOKIE)
            )
        except HTTPException as exc:  # not signed in: the same answer the route would give
            return JSONResponse(
                status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers
            )
        key = scoped_key(principal.rate_key, key)

        body = await request.body()
        request_hash = hashlib.sha256(request.url.path.encode() + b"\0" + body).hexdigest()
        store: IdempotencyStore = request.app.state.idempotency_store

        existing = await store.reserve(key, request_hash)
        if existing is not None:
            if existing.request_hash != request_hash:
                return JSONResponse(
                    status_code=422,
                    content={"detail": f"{HEADER} was already used with a different request"},
                )
            if existing.status_code is None:
                # Reserved but not finished: a concurrent request owns this key.
                return JSONResponse(
                    status_code=409,
                    content={"detail": f"a request with this {HEADER} is in progress"},
                )
            return JSONResponse(status_code=existing.status_code, content=existing.response_body)

        try:
            response = await call_next(request)
            response_body = b"".join([chunk async for chunk in response.body_iterator])  # type: ignore[attr-defined]
        except Exception:
            await store.release(key)
            raise

        if 200 <= response.status_code < 300:
            await store.complete(key, response.status_code, json.loads(response_body))
        else:
            # Nothing durable happened; let the client fix the request and retry
            # with the same key rather than locking them out for 24 hours.
            await store.release(key)

        return Response(
            content=response_body,
            status_code=response.status_code,
            headers=dict(response.headers),
            media_type=response.media_type,
        )
