# Dispatch Engine

[![CI](https://github.com/aysegultulumtas/dispatch_engine/actions/workflows/ci.yml/badge.svg)](https://github.com/aysegultulumtas/dispatch_engine/actions/workflows/ci.yml)

A dispatch system for field-service teams (heating, plumbing, electrical,
appliance repair). Dispatchers plan the crew's day on one screen. An optimizer
books the waiting jobs and explains every booking. Technicians run their day
from their phone.

This repository is the backend: a FastAPI modular monolith with PostgreSQL, a
Redis/RQ worker and OR-Tools. The web app is a separate, private repository
(dispatch-helper-ui; the live demo below runs it, and access to the code is
available on request).

**Live demo: <https://140-86-208-183.sslip.io>**. The sign-in page lists the demo accounts. The demo day reloads twice a day, and every visitor shares the same accounts.

![Dispatcher board: unassigned queue on the left, one timeline row per technician](docs/images/board.png)

## What it does

The web app is in English or Turkish: it follows the browser's language and has
a switch in the header.

**For the dispatcher**

- A job is opened while the customer is on the phone. Find the caller by number
  or name, see their appliances and last jobs, pick a service type (title, skill,
  duration and price fill in), then tap a day and an arrival time. For a saved
  customer that is eight taps on a phone; a browser test counts them.
- A queue of waiting jobs, most urgent first, coloured when an arrival window
  is about to close or has been missed.
- A timeline per technician, and a map of jobs and technician bases.
- Drag a job onto a technician and a time. The server checks skill, job limit,
  shift, time off, arrival window and drive time from the previous job. A
  rejected move snaps back with the server's reason.
- Each technician's hours: shift, daily break, weekly days off, and leave of
  whole days or a few hours. Nothing is booked in time off, by hand or by the
  optimizer. If a new leave runs into booked work, the app lists the jobs and
  offers to send them back to the queue. Why somebody is away is never asked.
- **Optimize** books every waiting job in one go, then explains the result:
  why each job landed where it did, and why the rest is still waiting.
- Changes made elsewhere (another dispatcher, a technician in the field) show
  up without a reload.
- Jobs, technicians and customers can be added, edited and removed. A change
  that would break a booked job (a skill it needs, a shift it no longer fits)
  is refused with the reason, and a job's edits are kept in its history. A place
  is set by clicking the map, or by pasting coordinates or a map link.
- A visit that could not finish the work says why: nobody was in, a part is
  missing, or it takes another visit. The work stays in the queue as a linked
  follow-up with the same details and the technician's note. One that waits for a
  part is left alone by **Optimize** until somebody presses "Part arrived", and the
  queue can be narrowed to those.
- The firm's own service types (name, skill, duration, price), typed in or
  started from a ready-made list for its trade.
- Saved customers with their job history, and a report of jobs by status,
  technician, skill and customer with a CSV export. Visits that did not finish the
  work are counted apart from the work done, by reason.
- The team, the customer list and the customers' appliances can be loaded from
  spreadsheets (CSV), with a preview that says which rows are left out and why.
- A printable service slip per visit: the firm's details, the customer, what
  was done, the fee or "under warranty", and places to sign.
- A WhatsApp button on every job, also on the technician's phone, with the
  message that fits it now already written: the appointment, "on the way" with
  the estimated arrival, or done with the price. A person reads it and presses
  send; the app sends nothing. The firm can word the three texts itself.
- Customers' appliances (serial number, warranty, maintenance interval) and a
  list of those due for periodic maintenance, overdue first: call the customer
  or open the visit from there. Finishing it sets the next date.
- Collections: what each visit cost, what has been paid and what is still owed,
  longest waiting first, and the money received in the last 30 days by cash,
  card or bank transfer. Part payments are fine; more than is owed is refused.
  A mistaken entry is removed and stays in the job's history.

![Map view: job dots and technician bases across Istanbul](docs/images/map.jpg)

![Maintenance list: appliances due for service, overdue first, each with a button to open the visit](docs/images/maintenance.png)

**For the technician**

- Today's jobs in order, the next one highlighted, and one large button for
  the next step: *Start driving → I've arrived → Complete job*.
- **Not finished**, for when the work cannot be done: pick the reason, write which
  part is missing, and the office has the follow-up in its queue.
- Navigation to the address, a call button and notes. The page can be added to
  the phone's home screen.
- On site, the service report (work done, device, fee or warranty) is filled in
  on the phone and ends up on the slip, and the money taken at the door is
  recorded there.

<p>
  <img src="docs/images/run.png" alt="Optimizer run: booked jobs with the drive to each, compared with one-at-a-time dispatch" width="66%">
  <img src="docs/images/technician.png" alt="Technician view on a phone: next job with Navigate, Call and Start driving" width="25%">
</p>

## Why an optimizer

By hand, a dispatcher takes the most urgent job and sends the nearest
technician who can do it, then the next. It is sensible and short-sighted:
early bookings use up the technicians that later jobs needed.

The optimizer plans each day as a vehicle routing problem with time windows
(OR-Tools). Technicians are vehicles leaving home at the start of their shift,
and jobs are visits with a duration and an arrival window. It places as many
jobs as possible, most urgent first, and only then minimises driving. Every
run also replays the same input the by-hand way, so the gain is measured on
each run rather than claimed once. On the demo day (40 jobs, 8 technicians,
Istanbul, nothing booked yet):

| Jobs one at a time, each to… | Jobs booked | Driving to them |
| ---------------------------- | ----------- | --------------- |
| whoever can start first      | 35          | 1051 min        |
| the nearest technician       | 33          | 685 min         |
| Optimizer (VRPTW)            | 37          | 557 min         |

The fair comparison is with the nearest technician: four more jobs booked, with
about a quarter less driving per job (15 min against 21). Against "whoever can
start first" the driving falls by almost half, but that is a weak opponent.
With eight jobs already booked, as the live demo starts, the optimizer places
24 of the remaining 32 with 334 minutes of driving; nearest places 23 with 422.
One more job waits there for a part, so neither books it.

It is not only that day. The same comparison on five generated days:

| Day (seed) | Nearest: jobs, min per job | Optimizer: jobs, min per job |
| ---------- | -------------------------- | ---------------------------- |
| demo (2026) | 33, 20.8                  | 37, 15.1                     |
| 1          | 35, 22.5                   | 38, 14.8                     |
| 2          | 38, 20.5                   | 39, 12.8                     |
| 3          | 36, 21.0                   | 39, 16.2                     |
| 4          | 33, 20.7                   | 38, 16.1                     |

More jobs on every day, and 22–37% less driving per job. Read the figures for
what they are: the data is synthetic, and drive time is a straight-line
estimate (distance × 1.3 at 25 km/h), not a road route.

The search is limited to 2 seconds per day by default, so its result depends on
the machine. These figures are from one laptop (OR-Tools 9.15.6755, Python
3.13), where repeated runs gave 557 to 561 minutes; with 5 seconds it books 38
jobs with 523 minutes.

The solver's plan is advice, not a decision. Each booking is checked again
against the same rules as a manual booking, under row locks, before it is
saved. The explanation comes from those checks too, not from the solver: for
each job left waiting it names the first rule that stops it, such as "all 3
plumbing technicians are booked 09:00–12:00", along with the bookings holding
that time.

## Architecture

```mermaid
flowchart LR
  subgraph browser [Browser]
    D[Dispatcher console]
    T[Technician phone view]
  end
  D -- HTTPS --> C[Caddy]
  T -- HTTPS --> C
  C -- "/v1 (REST + SSE)" --> A[API: FastAPI]
  C -- pages --> U[UI server: TanStack Start]
  A -- SQL --> P[(PostgreSQL: source of truth)]
  A -- "queue a run" --> R[(Redis)]
  R --> W[Worker: RQ + OR-Tools]
  W -- SQL --> P
```

One Docker image holds both the API and the worker; they differ only in the
command they run. Inside the image the code is split into four layers, and
the business rules import neither the web framework nor the database:

```
domain/   jobs, technicians, scheduling rules, optimizer, explanations   (plain Python + OR-Tools)
api/      routes, schemas, sign-in and roles, idempotency, rate limits, live feeds
infra/    PostgreSQL repositories (SQLAlchemy 2.0 async, Alembic), Redis queue and buckets
worker/   batch dispatch runs, hourly maintenance sweep, twice-daily demo reset
```

### Technical decisions

- **A modular monolith, not services.** One codebase and one image, with clear
  layer boundaries. A batch run is the only CPU-heavy work, and it already has
  its own process (the worker).
- **PostgreSQL is the source of truth; Redis is only transport.** A dispatch
  run is a row first and a queue entry second. If Redis loses it, an hourly
  sweep puts it back in the queue or fails it as stale.
- **Rules live in one place.** Manual bookings, drag-and-drop and the
  optimizer all pass the same `check_fit`. Writes lock the technician, then
  the job, so two dispatchers cannot book the same hour twice; a test proves
  this, and it fails when the lock is removed.
- **One spelling per skill.** Work is matched to technicians by exact text.
  Whoever writes a skill (a form, a spreadsheet, the API) gets the spelling that
  is already in use, so "Kombi" and "KOMBİ" never end up as two skills.
- **Server-side sessions, not JWTs.** A session can be revoked (sign-out,
  demo reset). The UI reaches the API through its own origin, so the cookie
  is first-party in every browser, Safari and iOS included.
- **Idempotency keys on every write.** The web app retries a write whose
  answer was lost, and the server replays the first answer instead of
  repeating the action.
- **Server-Sent Events, not WebSockets.** Updates only flow from server to
  browser. Every change is a row in `job_events` with a global sequence
  number; a reconnecting browser resumes from the last one it saw.
- **Reads do not grow with the history.** Counting happens in SQL, lists that
  grow with the years come a page at a time, and the team is read with its open
  jobs only. With 20,000 jobs every page of the web app opens with at most 8
  requests (it used to be over 100), and a change made elsewhere costs an open
  screen 3 at most.
- **Straight-line drive times, not a map API.** For one city, distance × 1.3
  at 25 km/h orders the day well enough, at no cost and with no outage risk.
  Real road routing is on the roadmap.

## Quality

- **Backend:** over 500 tests, run in CI against real PostgreSQL and Redis
  (concurrency, sessions, idempotency, optimizer invariants on random
  scenarios); `ruff` and `mypy --strict`; migrations tested down and up again.
- **Web app:** `tsc`, ESLint, Vitest, and Playwright end-to-end tests in CI
  against this backend: drag-and-drop booking, a rejected move, an optimizer
  run, opening a job and the technician flow on a phone-sized screen, sign-ins,
  CSV import, maintenance and reports.
- **Accessibility:** Lighthouse scored 100 on the board, runs, sign-in and
  technician screens (December 2026). Every drag-and-drop action has a keyboard
  alternative.

## Try it locally

```sh
docker compose up --build
docker compose run --rm migrate python -m dispatch_engine.demo reset   # demo day; wipes all data
```

This starts PostgreSQL, Redis, migrations, the API on <http://localhost:8000>
(interactive docs at `/docs`) and the worker. For the web app (a private repository, so this step needs access),
clone dispatch-helper-ui into `dispatch-helper-ui/` and run `npm install && npm run dev`, then open
<http://localhost:8080>. The sign-in page lists the demo accounts:

| Role       | Email                                                      | Password          |
| ---------- | ---------------------------------------------------------- | ----------------- |
| Dispatcher | `dispatcher@example.com`                                   | `dispatcher-demo` |
| Technician | `ahmet.yilmaz@example.com` (any crew member, `first.last@example.com`) | `technician-demo` |

The demo day has 8 technicians and 40 jobs across Istanbul. It is the current
day until 13:00 Istanbul time, then the next day.

Once a database holds the demo, an admin (or the API key) can reload it with
`POST /v1/admin/demo/reset`. The worker also reloads it after 04:00 and after
13:00 Istanbul time (the demo day is today until 13:00, then tomorrow), so a
public demo always has a day with work ahead. Both refuse
a database that was never loaded as a demo (it has no demo dispatcher
account), so the same image can run a pilot without any chance of a scheduled
wipe. The command line above loads the demo into an empty database and refuses
one that holds anything else.

## Development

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

```sh
uv run pytest                            # Postgres/Redis tests need `docker compose up -d postgres redis`
uv run pytest --cov                      # with coverage report
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

Postgres-backed tests run against a separate `dispatch_test` database (created
by `docker/init-test-db.sql`) and skip when it is unreachable; in CI they are
required.

## Deploy

One small server runs everything with Docker Compose: `docker-compose.prod.yml`
on top of the development file adds the UI and Caddy (HTTPS, one origin for the
UI and the API) and publishes nothing but ports 80/443. For every commit on
`main` that passes CI, in either repository, GitHub Actions builds the image,
pushes it to ghcr.io (the server is too small to build it) and deploys it over
an SSH key restricted to one script. The script pins the tested commit's image,
and never moves this repository back to an older one. Step by step, from an
Oracle Cloud Always Free instance to teardown: [docs/deploy.md](docs/deploy.md).

## API reference

All data endpoints are versioned under `/v1`; `/health` and `/ready` stay at
the root so probes never depend on an API version.

| Method | Path                            | Notes                                           |
| ------ | ------------------------------- | ----------------------------------------------- |
| POST   | `/v1/technicians`               | `{name, max_jobs, skills[], shift_start?, shift_end?, break_start?, break_end?, days_off?[], home_lat?, home_lng?}`; `days_off` are weekdays, 1 (Monday) to 7 |
| GET    | `/v1/technicians`               | includes current `load` and `leaves`; paginated |
| PUT    | `/v1/technicians/{id}`          | replace the details; `409` if booked work would break |
| POST   | `/v1/technicians/{id}/leaves`   | `{starts_at, ends_at, release_jobs?}`; `409` naming the `jobs` booked then, unless `release_jobs` sends them back to the queue |
| DELETE | `/v1/technicians/{id}/leaves/{leave_id}` | take leave back                        |
| DELETE | `/v1/technicians/{id}`          | only with nothing booked; ends their sign-in    |
| GET    | `/v1/technicians/{id}/login`    | the address they sign in with, or `null`        |
| PUT    | `/v1/technicians/{id}/login`    | `{email, password}`; give or reset their sign-in, ending their sessions |
| POST   | `/v1/customers`                 | `{name, phone?, address?, lat?, lng?, notes?}`  |
| GET    | `/v1/customers`                 | by name (Turkish alphabet), paginated, each with how many jobs, unfinished jobs and devices they have; `?q=` finds how words of the name or address begin, or part of the phone number, whatever the capitals, Turkish letters or spacing |
| PUT    | `/v1/customers/{id}`            | a new name or phone also reaches their unfinished jobs that carried the old one |
| DELETE | `/v1/customers/{id}`            | only with no unfinished job; past jobs stay, their devices go |
| POST   | `/v1/devices`                   | `{customer_id, name, skill, serial_number?, warranty_until?, interval_months?, last_maintenance_on?, next_due_on?, notes?}`; the next date defaults to last maintenance plus the interval (12 months) |
| GET    | `/v1/devices`                   | paginated; `?customer_id=` for one customer's   |
| PUT, DELETE | `/v1/devices/{id}`         | replace or remove; a new name or serial number reaches its unfinished jobs |
| POST, GET | `/v1/service-types`          | `{name, skill, duration_min?, fee_kurus?}`; what the firm sells by name, no name twice; listed by name, paginated |
| PUT, DELETE | `/v1/service-types/{id}`   | replace or remove; jobs already opened do not change |
| GET    | `/v1/service-types/starter-sets` | ready-made lists by trade                      |
| POST   | `/v1/service-types/starter-sets/{key}` | add one, except what is already there; answers with what was added |
| GET    | `/v1/maintenance`               | devices due by `?by=YYYY-MM-DD` (default: in 30 days), oldest first, paginated, with the customer and any visit already opened |
| POST   | `/v1/technicians/import`, `/v1/customers/import` | a CSV body (at most 1 MB, 5,000 rows, Turkish or English headers); adds the new rows, reports the others by row and column |
| POST   | `/v1/devices/import`            | the same for appliances; a row finds its registered owner by name and phone (and address, for an owner with two), and is left out if none or several fit |
| POST   | `.../import/preview`            | the same report, writing nothing                |
| POST   | `/v1/jobs`                      | `{title, skill, priority?, duration_min?, window_start?, window_end?, lat?, lng?, address?, customer_id?, customer_name?, customer_phone?, notes?, device_id?, maintenance?, quoted_fee_kurus?, awaiting_parts?}`; the device must be that customer's; the quoted fee is what they were told, not what is owed; a run leaves a job with `awaiting_parts` in the queue |
| GET    | `/v1/jobs`, `/v1/jobs/{id}`     | list is paginated and narrowed by any of `?status=` (repeatable), `?technician_id=`, `?customer_id=`, `?from=` and `?to=` (the day a job is booked for, else its window's, else the day it was entered); `?day=YYYY-MM-DD` keeps the waiting jobs and that day's bookings, `?unpaid=true` the visits with money still owed, longest waiting first; `?latest=true` puts the last visit first |
| PUT    | `/v1/jobs/{id}`                 | replace a waiting or booked job's details; a booked one must still fit |
| DELETE | `/v1/jobs/{id}`                 | waiting or cancelled jobs only                  |
| GET    | `/v1/jobs/{id}/events`          | audit trail: status and schedule changes + actor |
| POST   | `/v1/jobs/{id}/dispatch`        | synchronous; whoever can start it first          |
| POST   | `/v1/jobs/{id}/assign`          | `{technician_id, scheduled_start}`; place or move by hand, every rule re-checked |
| POST   | `/v1/jobs/{id}/unassign`        | back to the queue, until the technician sets off |
| POST   | `/v1/jobs/{id}/transition`      | `{to: en_route\|on_site\|completed\|cancelled}` |
| POST   | `/v1/jobs/{id}/complete`        | same as transition to `completed`               |
| POST   | `/v1/jobs/{id}/incomplete`      | `{outcome: customer_absent\|awaiting_parts\|return_visit, note?}`; the visit is over and the work is not: the job is completed with that `outcome`, and a follow-up (`follows_job_id`) joins the queue with its details and the note; a missing part has to be named |
| POST   | `/v1/jobs/{id}/notes`           | `{text}`; a note on the job's record, by its technician or a dispatcher |
| GET    | `/v1/jobs/{id}/message`         | what the customer can be told now, `{kind: appointment\|on_the_way\|done, text, url}`, or `null`; `url` opens WhatsApp with the text written, and is `null` without a mobile number |
| POST   | `/v1/jobs/{id}/messages`        | `{kind}`; note in the history that the message was opened (not sent: that cannot be known) |
| PUT    | `/v1/jobs/{id}/report`          | `{work_done, device?, under_warranty?, fee_kurus?}`; once the technician is on site, by them or a dispatcher; no fee under warranty |
| GET    | `/v1/jobs/{id}/slip`            | the job with the firm's details and the technician's name, to print |
| POST   | `/v1/jobs/{id}/payments`        | `{amount_kurus, method: cash\|card\|transfer, received_on?, note?}`; at most what is still owed, by the job's technician or a dispatcher (only a dispatcher may date it back) |
| GET    | `/v1/jobs/{id}/payments`        | what has been paid for the visit, oldest first |
| DELETE | `/v1/jobs/{id}/payments/{payment_id}` | a mistaken entry (dispatchers); the history keeps it |
| GET    | `/v1/payments`                  | everything collected since `?since=YYYY-MM-DD` (default: the last 30 days), the latest first, with the job and customer, paginated (dispatchers) |
| GET    | `/v1/payments/summary`          | what is owed today over all visits, and what came in since `?since=`, by method (dispatchers) |
| GET    | `/v1/reports`                   | jobs counted by status (visits that did not finish the work by reason), technician, skill and busiest customer; `?days=7` for the last seven, all without it (dispatchers) |
| GET    | `/v1/reports/jobs`              | the jobs behind it in one answer, for a spreadsheet; `?from=` and `?to=` (dispatchers) |
| GET, PUT | `/v1/company`                 | `{name, address?, phone?, email?, slip_note?, messages?}`; who the slips are issued by, the terms printed under them, and the text of each message to customers (left out or empty: the standard one) (dispatchers) |
| POST   | `/v1/dispatch-runs`             | `202`; queues "dispatch every pending job"      |
| GET    | `/v1/dispatch-runs`             | recent runs, newest first                       |
| GET    | `/v1/dispatch-runs/{id}`        | status, bookings with their drive, and the run's explanation |
| GET    | `/v1/dispatch-runs/{id}/jobs`   | title and arrival window of every job the run mentions |
| GET    | `/v1/dispatch-runs/{id}/events` | Server-Sent Events, closes on a terminal status |
| GET    | `/v1/events/stream`             | live change feed (SSE), see below               |
| POST   | `/v1/auth/login`, `/v1/auth/logout`; GET `/v1/auth/me` | session sign-in |
| POST   | `/v1/auth/password`             | `{current_password, new_password}`; your other sessions end |
| GET    | `/v1/auth/demo`                 | open to all: `{demo}`, so the UI knows which it serves |
| GET    | `/v1/me/jobs`                   | the signed-in technician's day, each job with its `message` |
| POST   | `/v1/admin/demo/reset`          | admin only; reload the demo day (refused unless the database is a demo) |
| GET    | `/health`                       | liveness, no dependencies checked               |
| GET    | `/ready`                        | readiness, pings Postgres + Redis               |

### Scheduling rules

A job's lifecycle is `pending → assigned → en_route → on_site → completed`,
with `cancelled` reachable from any open state. Assigning checks, on the
server and in one transaction: skill, the technician's open-job cap, their
shift and time off, the customer's arrival window, and overlap with their other
jobs with drive time in between (haversine distance, road factor 1.3, 25 km/h).
A violation is `409 {"detail": "<why>", "code": "<rule>"}`. Concurrent
assignments lock the technician's row, so two dispatchers can never book the
same hour twice. Times are stored in UTC; shifts and breaks are wall-clock times
in the operating timezone (Europe/Istanbul).

Time off is a weekly day off, leave from one moment to another, or the daily
break. No minute of a job may fall in it, and a drive next to it is not taken out
of it: with a break from 12:30 to 13:30, a job 20 minutes away from one that ends
at 12:20 starts at 13:40 at the earliest. Driving to a job is working time and a
break is not (İş Kanunu, articles 66 and 68). A change of hours or a new leave is
checked against what is already booked, and refused with those `jobs` in the
answer; leave may send them back to the queue instead, except work the technician
has already set off for.

Completing a job marked `maintenance` records that day as the device's last
maintenance, in the same transaction, and sets the next one an interval later
(the same day of the month, or the month's last day). A repair visit on the
same device changes nothing.

### Messages to customers

`domain/messages.py` decides which message fits a job and what it says; the web
app only shows the link. A text is filled in from the job: `{müşteri}`, `{iş}`,
`{teknisyen}`, `{gün}`, `{saat}`, `{varış}`, `{ücret}`, `{firma}`, `{telefon}`.
A line asking for something unknown is left out whole (if that leaves nothing,
the standard text is used), and a text with a field that does not exist is
refused when it is saved.

- **The number** becomes `wa.me`'s: `0532 111 22 33`, `+90 532…` and `532…` are
  all `90532…`, a number from abroad keeps its country code, and a landline or
  half a number gives no link.
- **The estimated arrival** is the moment the technician set off plus the same
  drive estimate the optimizer uses, from their previous job that day or from
  home, rounded up to five minutes and never before the promised hours. Without
  both places on the map, no arrival is told.
- **Only information.** Under Turkish law (6563, İYS) a message that advertises
  or greets needs the customer's consent, so no standard text does either.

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

Accounts: a dispatcher gives each technician their sign-in (and resets a
forgotten password) from the technician list, and anyone signed in can change
their own password; both need at least 12 characters. The demo reset seeds a
dispatcher and one account per technician (public demo credentials on
`example.com`, listed on the sign-in page), which nobody can change. The first
dispatcher or admin of a real installation is created by an operator, who
types the password in the terminal:

```sh
docker compose run --rm migrate python -m dispatch_engine.admin create-account   --email ops@example.com --name "Ops" --role admin
```

The same operator command line resets a dispatcher's or admin's password
(`reset-password --email`), closes an account (`disable-account --email`),
writes everything stored as CSV files in a zip (`export > export.zip`, or one
person's records with `--phone`/`--name`) and anonymizes a customer's records
on request (`erase-person`, which only lists them until `--yes`).

### Idempotency

Every `POST` under `/v1` (creates, field steps, notes; not sign-in/out) accepts
an optional `Idempotency-Key` header (Stripe pattern); the web app sends one on
every write and retries a write whose answer was lost with the same key. Replaying the same key with the same
body returns the original status and body without repeating the side effect;
the same key with a different body → `422`; a key whose first request is still
running → `409`. Keys are stored in Postgres (`idempotency_keys`) and expire
after 24 hours.

### Pagination

The technician, job, customer, device, maintenance and payment lists are
keyset-paginated: `?limit=` (default 50, max 200) and `?cursor=`. The body stays a plain array;
when there is another page the response carries an `X-Next-Cursor` header —
pass it back as `?cursor=`. A cursor holds the last row's position in that
list's own order (`(created_at, id)` unless the table above says otherwise), so
a row added or removed in between neither repeats nor hides another. One that
does not decode → `422`.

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
the lists while the stream is down. Transactions that change jobs queue behind
one transaction-scoped advisory lock, taken before their first row lock, so
`seq` order is commit order: a cursor never steps past an event that another
transaction is still writing.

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
reschedule, note, service report, payment and opened message is appended to
`job_events` with the actor that caused it:
the signed-in person's email, `api-key` for the machine key, or
`worker:<run_id>` for a batch run. `GET /v1/jobs/{id}/events` returns them
oldest first. Rows are never updated or deleted. Removing a job or a technician
only hides the row (`deleted_at`): its history stays, and a `deleted` event tells
open screens.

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
transition) return `409` with a `code`; malformed payloads return `422` (which includes dates outside 2000–2099, shift times with a UTC offset and text the database cannot store). A
single `/jobs/{id}/dispatch` call stays synchronous and cheap (greedy: whoever
can start it first). `/dispatch-runs` hands every waiting job to the worker (a
separate process, see `dispatch_engine.worker`), because solving is CPU work
that would block the event loop; Postgres stays the source of truth even if
Redis is momentarily down. If the queue cannot be reached at all, the request answers
`503` and the run is recorded as failed, so nothing is left waiting.

### The optimizer

Each day is a vehicle routing problem with time windows, solved with OR-Tools'
routing library (`domain/optimizer.py`): technicians are vehicles that leave
home at the start of their shift, jobs are visits with a service time and an
arrival window, skills restrict which vehicle may serve a visit, and the cap on
open jobs is a capacity. Jobs already booked are fixed to their technician and
time. Whoever is away all day is left out; a break or a few hours' leave is a
vehicle break, which takes its own time on top of any drive. Leaving a job out costs a penalty that grows 4x per priority level and
dwarfs any drive time, so the solver maximises priority-weighted jobs
first, and only then minimises driving. Drive time is a haversine
estimate (×1.3 road factor, 25 km/h); no map API. The plan is then re-checked
job by job against the same rules a manual booking passes, under row locks.

Every run explains itself (`domain/explain.py`, `GET /v1/dispatch-runs/{id}`):
the drive to each booked job and where from, and for each job left waiting one
reason, checked in the order a dispatcher would ask (its part is not here, nobody has the
skill, the window already closed, everyone is at their job limit, whoever could do it is on
leave, nobody works then, the time is booked up — with the bookings holding it). Each run also replays the
same input through one-at-a-time, nearest-technician dispatch for comparison (see
[Why an optimizer](#why-an-optimizer)).

## Known limits

This is a pilot-sized product: one company, one city, a small crew.

- **One server, one Redis.** The demo runs on a single machine with no
  failover. If Redis goes down, batch dispatch pauses and rate limits are
  counted per API process. Runs already recorded are safe, because Postgres is
  the source of truth. Redis Sentinel (1 replica + 3 sentinels, quorum 2) is
  the standard fix, but on one server it would add moving parts without
  removing the server itself as the single point of failure. It becomes worth
  it with a pilot.
- **Backups stay on the server.** The production stack dumps the database
  daily and keeps 14 days, which covers a bad migration or a mistaken delete,
  not the loss of the machine
  unless the dumps are copied off it (`deploy/pull-backup.sh`).
- **Accounts are local, one organisation.** No SSO/OAuth, no password reset by
  email (a dispatcher sets a technician a new one), no multi-tenancy. The
  machine API key is a single shared secret with full access.
- **Demo accounts are shared.** Every visitor signs in as the same dispatcher,
  so visitors share its rate limit and see each other's changes (live, which
  is half the point).
- **Drive times are estimates.** Straight-line distance × 1.3 at 25 km/h, with
  no traffic.
- **The technician app needs a connection.** There is no offline mode.

## Roadmap

Deliberately out of scope for the pilot:

- multi-tenancy, subscription billing, online card payments and e-invoices
  (payments taken are recorded, not processed)
- messages that send themselves (SMS, email, WhatsApp's business API), a
  customer portal
- offline mode, photos and signatures, a native mobile app
- inventory and parts
- routing on the real road network (OSRM or a commercial API) instead of
  straight-line estimates
- Kafka or WebSockets (SSE and one worker cover today's one-way, low-volume
  traffic)
