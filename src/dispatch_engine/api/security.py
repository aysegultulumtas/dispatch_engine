"""Who is calling, and what may they do.

Two ways in, both declared through fastapi.security so they show up in OpenAPI:

- `X-API-Key`: one shared secret for machines (scripts, CI, integrations), full
  access. There is no default key: an unset API_KEY fails the app at startup
  (see create_app), since a hardcoded fallback would be a production backdoor.
- A session cookie for people, set by POST /v1/auth/login. httpOnly (no script
  can read it), Secure, SameSite=Lax, and `__Host-` prefixed (only this exact
  origin may set it). The browser UI reaches the API through its own origin
  (a proxy), so the cookie is first-party everywhere, Safari and iOS included.

Cookie-authenticated writes must also come from the same origin (Fetch
Metadata, falling back to Origin): SameSite already stops most cross-site
requests, this closes the rest.
"""

import hashlib
import hmac
import os
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyCookie, APIKeyHeader

from dispatch_engine.infra.accounts import Account, AccountStore, Role

SESSION_COOKIE = "__Host-dispatch_session"

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
session_cookie = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)

# Local dev servers whose pages may send cookie-authenticated writes. A deployed
# UI is served from the API's own host, which needs no entry (see _same_origin).
TRUSTED_ORIGINS = frozenset(
    {"http://localhost:5173", "http://localhost:8080", "http://localhost:3000"}
)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_STAFF = frozenset({Role.ADMIN, Role.DISPATCHER})


def expected_api_key() -> str | None:
    """The configured key, or None when the operator never set one."""
    return os.environ.get("API_KEY") or None


@dataclass(frozen=True)
class Principal:
    role: Role
    account: Account | None  # None for the API key
    rate_key: str  # bucket name for rate limiting; never the secret itself

    @property
    def is_staff(self) -> bool:
        return self.role in _STAFF

    @property
    def technician_id(self) -> UUID | None:
        return self.account.technician_id if self.account else None

    @property
    def actor(self) -> str:
        """Who made a change, as the history names them: a person's email, or the API key."""
        return self.account.email if self.account else "api-key"


def _unauthenticated(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def _same_origin(request: Request) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    origin = request.headers.get("origin")
    if origin is None:
        return True  # not a browser
    # Browsers without Fetch Metadata still send Origin: a page on this host is ours.
    if origin in TRUSTED_ORIGINS:
        return True
    try:
        return urlsplit(origin).netloc == request.headers.get("host")
    except ValueError:  # e.g. an unclosed IPv6 bracket
        return False


async def current_principal(
    request: Request,
    presented_key: Annotated[str | None, Security(api_key_header)],
    session_token: Annotated[str | None, Security(session_cookie)],
) -> Principal:
    if presented_key is not None:
        expected = expected_api_key()
        if expected is None:  # pragma: no cover - create_app refuses to start without it
            raise HTTPException(status_code=500, detail="API_KEY is not configured")
        # Bytes: compare_digest refuses a str with non-ASCII characters in it.
        if not hmac.compare_digest(presented_key.encode(), expected.encode()):
            raise _unauthenticated("invalid or missing API key")
        digest = hashlib.sha256(presented_key.encode()).hexdigest()[:16]
        return Principal(role=Role.ADMIN, account=None, rate_key=f"key:{digest}")

    if session_token is not None:
        store: AccountStore = request.app.state.account_store
        account = await store.account_for(session_token)
        if account is not None:
            if request.method not in _SAFE_METHODS and not _same_origin(request):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="cross-site request refused"
                )
            return Principal(role=account.role, account=account, rate_key=f"user:{account.id}")

    raise _unauthenticated("authentication required")


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


def require_staff(principal: CurrentPrincipal) -> Principal:
    """Dispatchers, admins and machine clients; technicians use their own endpoints."""
    if not principal.is_staff:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="dispatcher access only")
    return principal


def require_admin(principal: CurrentPrincipal) -> Principal:
    if principal.role is not Role.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin access only")
    return principal


def require_same_origin(request: Request) -> None:
    """For endpoints that touch the session cookie without needing one (sign in/out):
    a page on another site must not be able to sign a visitor in or out."""
    if not _same_origin(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="cross-site request refused"
        )


Staff = Annotated[Principal, Depends(require_staff)]
