from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security, status

from dispatch_engine.infra.accounts import SESSION_TTL, AccountStore

from ..ratelimit import login_rate_limit, rate_limit
from ..schemas import AccountRead, LoginRequest
from ..security import SESSION_COOKIE, CurrentPrincipal, require_same_origin, session_cookie

router = APIRouter(prefix="/auth", tags=["auth"])


def _store(request: Request) -> AccountStore:
    store: AccountStore = request.app.state.account_store
    return store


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


@router.get("/me", dependencies=[Depends(rate_limit)])
async def me(principal: CurrentPrincipal) -> AccountRead:
    return AccountRead.from_account(principal.account, principal.role)
