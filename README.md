# dispatch-engine

Capacity- and skill-aware job assignment for field-service technicians.
A modular monolith: framework-free domain rules, a FastAPI edge, and a
PostgreSQL repository behind a small protocol.

```
api/      FastAPI routes + Pydantic schemas   (HTTP shape only)
domain/   Job, Technician, DispatchEngine     (rules, no framework imports)
infra/    SQLAlchemy 2.0 async + Alembic      (storage shape only)
```

## Run with Docker

```sh
docker compose up --build
```

Starts Postgres + Redis, applies migrations (`migrate` service), then serves
the API on <http://localhost:8000> and starts the background `worker`.
Interactive docs: <http://localhost:8000/docs>.

Load a realistic demo day (8 technicians, 40 jobs in Istanbul; **wipes all data**):

```sh
docker compose run --rm migrate python -m dispatch_engine.demo reset
```

Once a database holds the demo, an admin (or the API key) can reload it with
`POST /v1/admin/demo/reset`, and the worker reloads it by itself once a day
after 04:00 Istanbul time, so a public demo starts every morning fresh. Both
refuse a database that was never loaded as a demo (it has no demo dispatcher
account): the same image can run a pilot without any chance of a scheduled
wipe. Only the command line above loads the demo into an empty database.

## Run locally

Requires [uv](https://docs.astral.sh/uv/) and Docker (for Postgres + Redis).

```sh
uv sync                                  # creates .venv with dev tools
docker compose up -d postgres redis
uv run alembic upgrade head
API_KEY=dev-local-key uv run uvicorn dispatch_engine.api.app:create_app --factory --reload  # terminal 1: API
uv run python -m dispatch_engine.worker                                                     # terminal 2: worker
```

`DATABASE_URL` / `REDIS_URL` default to
`postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch` and
`redis://localhost:6379/0` (see `.env.example`). `API_KEY` has no default: the
API refuses to start without one (the app is a uvicorn `--factory` for exactly
that reason).

**Windows:** the worker auto-selects RQ's `SimpleWorker` (in-process, no
`os.fork`) when `sys.platform == "win32"`; the container always uses the
regular forking `Worker` on Linux.

## Test

```sh
uv run pytest                            # unit + API tests, in-memory repository
uv run pytest --cov                      # with coverage report
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

Postgres-backed tests run against a separate `dispatch_test` database (created
by `docker/init-test-db.sql`) and skip when it is unreachable; in CI they are
required.

## API

All data endpoints are versioned under `/v1`; `/health` and `/ready` stay at
the root so probes never depend on an API version.

| Method | Path                            | Notes                                           |
| ------ | ------------------------------- | ----------------------------------------------- |
| POST   | `/v1/technicians`               | `{name, max_jobs, skills[], shift_start?, shift_end?, home_lat?, home_lng?}` |
| GET    | `/v1/technicians`               | includes current `load`; paginated              |
| POST   | `/v1/jobs`                      | `{title, skill, priority?, duration_min?, window_start?, window_end?, lat?, lng?, address?, customer_*?, notes?}` |
| GET    | `/v1/jobs`, `/v1/jobs/{id}`     | list is paginated; `?day=YYYY-MM-DD` keeps the waiting jobs and that day's bookings |
| GET    | `/v1/jobs/{id}/events`          | audit trail: status and schedule changes + actor |
| POST   | `/v1/jobs/{id}/dispatch`        | synchronous; whoever can start it first          |
| POST   | `/v1/jobs/{id}/assign`          | `{technician_id, scheduled_start}`; place or move by hand, every rule re-checked |
| POST   | `/v1/jobs/{id}/unassign`        | back to the queue, until the technician sets off |
| POST   | `/v1/jobs/{id}/transition`      | `{to: en_route\|on_site\|completed\|cancelled}` |
| POST   | `/v1/jobs/{id}/complete`        | same as transition to `completed`               |
| POST   | `/v1/jobs/{id}/notes`           | `{text}`; a note on the job's record, by its technician or a dispatcher |
| POST   | `/v1/dispatch-runs`             | `202`; queues "dispatch every pending job"      |
| GET    | `/v1/dispatch-runs`             | recent runs, newest first                       |
| GET    | `/v1/dispatch-runs/{id}`        | status, bookings with their drive, and the run's explanation |
| GET    | `/v1/dispatch-runs/{id}/events` | Server-Sent Events, closes on a terminal status |
| GET    | `/v1/events/stream`             | live change feed (SSE), see below               |
| POST   | `/v1/auth/login`, `/v1/auth/logout`; GET `/v1/auth/me` | session sign-in |
| GET    | `/v1/me/jobs`                   | the signed-in technician's day                  |
| POST   | `/v1/admin/demo/reset`          | admin only; reload the demo day (refused unless the database is a demo) |
| GET    | `/health`                       | liveness, no dependencies checked               |
| GET    | `/ready`                        | readiness, pings Postgres + Redis               |

### Scheduling rules

A job's lifecycle is `pending → assigned → en_route → on_site → completed`,
with `cancelled` reachable from any open state. Assigning checks, on the
server and in one transaction: skill, the technician's open-job cap, their
shift, the customer's arrival window, and overlap with their other jobs with
drive time in between (haversine distance, road factor 1.3, 25 km/h). A
violation is `409 {"detail": "<why>", "code": "<rule>"}`. Concurrent
assignments lock the technician's row, so two dispatchers can never book the
same hour twice. Times are stored in UTC; shifts are wall-clock times in the
operating timezone (Europe/Istanbul).

### Authentication and roles

Every `/v1` endpoint needs a caller; missing or invalid → `401`. Two ways in,
both declared in OpenAPI:

- **People** sign in with `POST /v1/auth/login {email, password}` (Argon2id
  hashes) and get a server-side session in a cookie: `__Host-` prefixed,
  `HttpOnly`, `Secure`, `SameSite=Lax`, 12 hours. Only the token's SHA-256 is
  stored, so a database dump does not hand out sessions; `POST /v1/auth/logout`
  revokes it. Cookie-authenticated writes from another site are refused (Fetch
  Metadata, then `Origin`). The browser UI reaches the API through its own
  origin (a proxy), so the cookie is first-party on every browser, including
  Safari and iOS.
- **Machines** (scripts, CI) send `X-API-Key: <API_KEY>`, compared in constant
  time, with full access.

Roles: `dispatcher` and `admin` use the whole API; a `technician` account is
tied to one technician and may only read its own jobs (`GET /v1/me/jobs`,
`GET /v1/jobs/{id}`) and move them `en_route → on_site → completed`. Someone
else's job is a `404`, not a `403`, so its existence does not leak.

Accounts: the demo reset seeds a dispatcher and one account per technician
(public demo credentials, listed on the sign-in page). Real accounts are
created by an operator; the password is read from the terminal:

```sh
docker compose run --rm migrate python -m dispatch_engine.admin create-account   --email ops@example.com --name "Ops" --role admin
```

### Idempotency

Every `POST` under `/v1` (creates, field steps, notes; not sign-in/out) accepts
an optional `Idempotency-Key` header (Stripe pattern); the web app sends one on
every write and retries a write whose answer was lost with the same key. Replaying the same key with the same
body returns the original status and body without repeating the side effect;
the same key with a different body → `422`; a key whose first request is still
running → `409`. Keys are stored in Postgres (`idempotency_keys`) and expire
after 24 hours.

### Pagination

`GET /v1/technicians` and `GET /v1/jobs` are keyset-paginated on `(created_at, id)`:
`?limit=` (default 50, max 200) and `?cursor=`. The body stays a plain array;
when there is another page the response carries an `X-Next-Cursor` header —
pass it back as `?cursor=`. A cursor that does not decode → `422`.

### Live status (SSE)

`GET /v1/dispatch-runs/{id}/events` is a `text/event-stream`: the current state
first, then one `data: <same JSON as GET /dispatch-runs/{id}>` event per status
change, closed after `succeeded`/`failed` (or after 10 minutes). Plain polling
of `GET /v1/dispatch-runs/{id}` keeps working.

```sh
curl -N -H "X-API-Key: dev-local-key" http://localhost:8000/v1/dispatch-runs/<id>/events
```

### Live change feed (SSE)

`GET /v1/events/stream` is one `text/event-stream` per signed-in screen. Every
job change is already an append-only row in `job_events` with a global `seq`;
the stream tails it and sends each as `id: <seq>` / `event: job`, so a browser
that reconnects (EventSource does on its own) resumes exactly where it left off
via `Last-Event-ID`. A client that has to open a new stream passes
`?after=<seq>` instead. Dispatchers get every change; a technician gets changes
to jobs that are, or just were, theirs. A quiet stream sends `event: ping`
every 15 s, a named event rather than a comment so page script can notice a
connection a proxy left hanging. The feed polls Postgres once a second and
gives its pooled connection back between polls; the UI falls back to polling
the lists while the stream is down.

### Rate limiting

Every `/v1` request spends one token from its caller's bucket in Redis (per
account, or per API key by hash; atomic Lua script): 120 tokens of burst,
refilled at 60 per minute. Sign-in has its own, tighter bucket per client
address (10, then one a minute). An empty bucket answers `429` with a
`Retry-After` header (seconds). If Redis is
unreachable, each API process keeps counting the same buckets in its own memory
until Redis is back (and logs a warning): limits get looser by the number of
processes but never disappear, sign-in included, and a broker outage, which
already pauses batch dispatch, does not take the whole API with it.

### Audit trail

Every job's creation, status change (`pending→assigned`, `assigned→completed`),
reschedule and note is appended to `job_events` with the actor that caused it: `api` for a request,
`worker:<run_id>` for a batch run, or the signed-in person's email (`api-key` for the machine key). `GET /v1/jobs/{id}/events` returns them
oldest first. Rows are never updated or deleted. There is no DELETE endpoint,
so there is no soft-delete either.

### Maintenance sweep

The worker runs a sweep at startup and then hourly (RQ's built-in scheduler,
`work(with_scheduler=True)`), with fixed rules: finished runs older than 30
days and idempotency keys older than 24 hours are deleted; a run `running` for
more than 15 minutes is failed as `stale: worker lost`; a run `queued` for
more than 5 minutes whose RQ job disappeared is re-enqueued under the same id.

### Observability

Logs are structured (structlog): human-readable on a TTY, JSON otherwise —
uvicorn and rq lines included. Every request gets an `X-Request-ID` (yours is
honoured, otherwise a uuid4), echoed on the response and attached to every log
line of that request; the worker attaches `run_id` the same way.

Tracing is OpenTelemetry (FastAPI, SQLAlchemy, Redis) and switches on only when
the standard `OTEL_EXPORTER_OTLP_ENDPOINT` is set (plus `OTEL_SERVICE_NAME` if
you like); without it no tracer is installed and nothing tries to export. When
on, `trace_id` is added to log lines. No collector ships with the compose
stack.

Rule violations (capacity, skill mismatch, schedule conflict, invalid
transition) return `409` with a `code`; malformed payloads return `422`. A
single `/jobs/{id}/dispatch` call stays synchronous and cheap (greedy: whoever
can start it first). `/dispatch-runs` hands every waiting job to the worker (a
separate process, see `dispatch_engine.worker`), because solving is CPU work
that would block the event loop; Postgres stays the source of truth even if
Redis is momentarily down.

### The optimizer

Each day is a vehicle routing problem with time windows, solved with OR-Tools'
routing library (`domain/optimizer.py`): technicians are vehicles that leave
home at the start of their shift, jobs are visits with a service time and an
arrival window, skills restrict which vehicle may serve a visit, and the cap on
open jobs is a capacity. Jobs already booked are fixed to their technician and
time. Leaving a job out costs a penalty that grows 4x per priority level and
dwarfs any drive time, so the solver places as many jobs as it can, most
urgent first, and only then minimises driving. Drive time is a haversine
estimate (×1.3 road factor, 25 km/h); no map API. The plan is then re-checked
job by job against the same rules a manual booking passes, under row locks.

Every run explains itself (`domain/explain.py`, `GET /v1/dispatch-runs/{id}`):
the drive to each booked job and where from, and for each job left waiting one
reason, checked in the order a dispatcher would ask (nobody has the skill, the
window already closed, everyone is at their job limit, nobody works then, the
time is booked up — with the bookings holding it). Each run also replays the
same input through one-at-a-time greedy dispatch for comparison. On the demo
day (40 jobs, 8 technicians):

|                          | Jobs booked | Driving to them |
| ------------------------ | ----------- | --------------- |
| Greedy, one at a time    | 35          | 1051 min, 332 km |
| Optimizer (VRPTW)        | 37          | 561 min, 174 km |

## Deploy

One small server runs everything with Docker Compose: `docker-compose.prod.yml`
on top of the development file adds the UI and Caddy (HTTPS, one origin for the
UI and the API) and publishes nothing but ports 80/443. Step by step, with cost
and teardown: [docs/deploy.md](docs/deploy.md).

## Known limits

- **Redis is a single instance (SPOF).** If it goes down, `POST /dispatch-runs`
  fails and the worker idles; already-recorded runs are safe because Postgres is
  the source of truth (Redis is transport only). Redis Sentinel (1 replica +
  3 sentinels, quorum 2) is the standard fix; the public demo runs on one
  server, where it would add operational surface without removing the server
  itself as the single point of failure. It becomes worth it with a pilot.
- **Accounts are local, one organisation.** No SSO/OAuth, no password reset by
  email, no multi-tenancy: a pilot company's handful of dispatchers and
  technicians is created by an operator. The machine API key is a single
  shared secret with full access.
