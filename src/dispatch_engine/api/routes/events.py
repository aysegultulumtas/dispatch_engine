"""Live change feed: one Server-Sent Events stream per signed-in screen.

Every job change already lands in job_events with a global `seq`; the stream
tails that table and sends each change as `id: <seq>`, so a browser that
reconnects (EventSource does it on its own) resumes exactly where it left off
via Last-Event-ID. Dispatchers see every change; a technician sees changes to
jobs that are, or just were, theirs.

A quiet stream still sends a `ping` event every 15 s. It is a named event,
not an SSE comment, on purpose: comments never reach page script, and a client
needs to see traffic to notice a connection that a proxy left hanging. Such a
client opens a new stream with `?after=<last seq>` (a fresh EventSource does
not send Last-Event-ID) and still misses nothing.

Postgres stays the source of truth and the transport is a 1 s poll on an
indexed column: cheap at pilot scale, nothing new to operate. Writers commit in
seq order (infra/postgres.py, lock_writes), so a cursor never steps past an
event that is still being written. The request's
database connection goes back to the pool between polls, so an idle screen
does not pin one. LISTEN/NOTIFY is the next step if polling ever shows up.

Signing in is checked when the stream opens and again before anything is sent
on it: a session that has ended since (sign-out, expiry, demo reset) ends the
stream instead of receiving job details for up to STREAM_LIFETIME more.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from functools import partial
from typing import Annotated

import anyio
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from dispatch_engine.infra.repository import Repository as RepositoryProtocol

from ..deps import Repository
from ..schemas import JobEventRead
from ..security import SESSION_COOKIE, CurrentPrincipal, Principal, current_principal

router = APIRouter(prefix="/events", tags=["events"])

POLL_INTERVAL = 1.0  # seconds between looks at the feed while it is quiet
HEARTBEAT_INTERVAL = 15.0  # keeps proxies from closing a quiet stream, and proves it is alive
STREAM_LIFETIME = timedelta(minutes=30)  # then the browser reconnects and resumes
BATCH = 200
RECONNECT_MS = 3000
MAX_SEQ = 2**63 - 1  # job_events.seq is a BIGINT


def resumed_from(last_event_id: str | None) -> int | None:
    """The seq in a Last-Event-ID header, or None for anything that is not one."""
    if last_event_id is None or not (last_event_id.isascii() and last_event_id.isdigit()):
        return None
    if len(last_event_id) > len(str(MAX_SEQ)):
        return None
    seq = int(last_event_id)
    return seq if seq <= MAX_SEQ else None


@router.get("/stream", response_class=StreamingResponse)
async def stream_changes(
    request: Request,
    repo: Repository,
    principal: CurrentPrincipal,
    last_event_id: Annotated[str | None, Header()] = None,
    after: Annotated[
        int | None, Query(ge=0, le=MAX_SEQ, description="resume past this seq")
    ] = None,
) -> StreamingResponse:
    if (resumed := resumed_from(last_event_id)) is not None:
        cursor = resumed  # the browser's own reconnect
    elif after is not None:
        cursor = after  # a client that had to open a new stream
    else:
        cursor = await repo.latest_job_event_seq()  # a fresh screen only needs what comes next
    await repo.commit()  # hand the connection back before the long-lived response starts
    return StreamingResponse(
        _changes(request, repo, principal, cursor, partial(_same_caller, request, principal)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _same_caller(request: Request, principal: Principal) -> bool:
    """Still signed in, as the same person with the same role, as at the start."""
    try:
        caller = await current_principal(
            request, request.headers.get("X-API-Key"), request.cookies.get(SESSION_COOKIE)
        )
    except HTTPException:
        return False
    return caller == principal


async def _changes(
    request: Request,
    repo: RepositoryProtocol,
    principal: Principal,
    cursor: int,
    still_allowed: Callable[[], Awaitable[bool]],
) -> AsyncIterator[str]:
    scope = None if principal.is_staff else principal.technician_id
    yield f"retry: {RECONNECT_MS}\n\n"
    deadline = anyio.current_time() + STREAM_LIFETIME.total_seconds()
    quiet_since = checked_at = anyio.current_time()
    while anyio.current_time() < deadline and not await request.is_disconnected():
        # A browser that goes away cancels this task. Cut off inside a query, the
        # connection is half closed and goes back to the pool broken: the next
        # requests answer 500. Shielded, the cancel lands between polls instead.
        with anyio.CancelScope(shield=True):
            events = await repo.list_job_events_after(cursor, BATCH, technician_id=scope)
            await repo.commit()
        if events or anyio.current_time() - checked_at >= HEARTBEAT_INTERVAL:
            with anyio.CancelScope(shield=True):  # reads the session: same rule as above
                if not await still_allowed():
                    return
            checked_at = anyio.current_time()
        for event in events:
            cursor = event.seq
            payload = JobEventRead.from_domain(event).model_dump_json()
            yield f"id: {event.seq}\nevent: job\ndata: {payload}\n\n"
        if events:
            quiet_since = anyio.current_time()
            continue
        if anyio.current_time() - quiet_since >= HEARTBEAT_INTERVAL:
            yield "event: ping\ndata: {}\n\n"
            quiet_since = anyio.current_time()
        await anyio.sleep(POLL_INTERVAL)
