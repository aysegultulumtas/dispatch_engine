from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security, status
from sqlalchemy.ext.asyncio import AsyncSession

from dispatch_engine.demo.seed import demo_loaded_at
from dispatch_engine.infra.accounts import (
    SESSION_TTL,
    AccountStore,
    hash_password,
    is_shared_demo,
)

from ..deps import get_db_session
from ..ratelimit import login_rate_limit, rate_limit
from ..schemas import AccountRead, DemoStatus, LoginRequest, PasswordChange
from ..security import SESSION_COOKIE, CurrentPrincipal, require_same_origin, session_cookie

router = APIRouter(prefix="/auth", tags=["auth"])


def _store(request: Request) -> AccountStore:
    store: AccountStore = request.app.state.account_store
    return store


@router.get("/demo")
async def demo(session: Annotated[AsyncSession, Depends(get_db_session)]) -> DemoStatus:
    """Whether this is a public demo. Open to all: the sign-in page asks before
    anyone has signed in, to decide whether to list the shared accounts."""
    return DemoStatus(demo=await demo_loaded_at(session) is not None)


@router.post("/login", dependencies=[Depends(require_same_origin), Depends(login_rate_limit)])
async def login(payload: LoginRequest, request: Request, response: Response) -> AccountRead:
    store = _store(request)
    account = await store.authenticate(payload.email, payload.password)
    if account is None:
        # One message for unknown email and wrong password: no account enumeration.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="email or password is incorrect"
        )
    response.set_cookie(
        SESSION_COOKIE,
        await store.open_session(account),
        max_age=int(SESSION_TTL.total_seconds()),
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return AccountRead.from_account(account, account.role)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_same_origin)],
)
async def logout(
    request: Request, token: Annotated[str | None, Security(session_cookie)]
) -> Response:
    if token is not None:
        await _store(request).close_session(token)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response


@router.post(
    "/password",
    status_code=status.HTTP_204_NO_CONTENT,
    # The login limit: the current password must not be guessable with a borrowed session.
    dependencies=[Depends(login_rate_limit)],
)
async def change_password(
    payload: PasswordChange,
    request: Request,
    principal: CurrentPrincipal,
    token: Annotated[str | None, Security(session_cookie)],
) -> None:
    """A signed-in person sets a new password; their other sessions end."""
    account = principal.account
    if account is None or token is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="an API key has no password")
    if is_shared_demo(account.email):
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="the demo's shared sign-ins cannot be changed"
        )
    store = _store(request)
    if await store.authenticate(account.email, payload.current_password) is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="the current password is not right")
    await store.set_password(account.id, hash_password(payload.new_password), keep_token=token)


@router.get("/me", dependencies=[Depends(rate_limit)])
async def me(principal: CurrentPrincipal) -> AccountRead:
    return AccountRead.from_account(principal.account, principal.role)
