# Deploying the demo

One small Linux server runs the whole stack with Docker Compose: the same
`docker-compose.yml` as local development, plus `docker-compose.prod.yml`,
which closes every port except Caddy's 80/443, adds the UI and Caddy, and
takes its secrets from `.env.prod`.

```
browser ──HTTPS──► Caddy ──/v1, /health, /ready, /docs──► api ──► Postgres
                     │                                     │
                     └──everything else──► ui (Node SSR)   Redis ◄── worker
```

The UI and the API share one origin, so the session cookie is first-party in
every browser (Safari and iOS included), and no CORS is involved.

**Cost** (December 2026): a Hetzner Cloud CX23 (2 vCPU, 4 GB RAM) is about
€5.50–6 a month including its IPv4 address; the Arm CAX11 works as well. Billing
is hourly with a monthly cap and stops when the server is deleted. Check
current prices on hetzner.com before ordering.

## 1. Create the server

In the Hetzner Cloud Console, create a project, then **Add Server**:

- **Location:** any EU location.
- **Image:** *Apps* → **Docker CE** (Ubuntu with Docker preinstalled).
- **Type:** CX23 (or CAX11 under Arm64).
- **Networking:** public IPv4 and IPv6.
- **SSH keys:** add your public key (`ssh-keygen -t ed25519` creates one; the
  public half is `~/.ssh/id_ed25519.pub`). With a key, password login stays off.
- **Firewalls:** create one that allows inbound TCP 22, 80, 443 and UDP 443
  only. It filters in front of the server, so a port published by mistake is
  still unreachable.

Note the server's IPv4 address (below: `203.0.113.10`) and connect once to
accept its host key and check Docker:

```sh
ssh root@203.0.113.10 docker version
```

Ubuntu installs security updates by itself; reboot now and then
(`ssh root@203.0.113.10 reboot`). Every container restarts on its own.

## 2. Point Docker at the server

Work from the backend checkout, with the UI repository cloned into
`dispatch-helper-ui/` inside it (the layout the compose files expect):

```sh
docker context create dispatch-demo --docker "host=ssh://root@203.0.113.10"
```

Images are built on the server. Only the build contexts travel there (each
repository's `.dockerignore` keeps them to what the image needs), so nothing
has to be cloned on the server and no repository credentials live there.

## 3. Secrets

Copy `.env.prod.example` to `.env.prod` and fill it in:

- `SITE_ADDRESS`: the server's IPv4 with dashes under sslip.io, e.g.
  `203-0-113-10.sslip.io` (it resolves to that address; Caddy obtains the
  certificate for it), or your own domain with an A record to the server.
- `API_KEY` and `POSTGRES_PASSWORD`: generate each with
  `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

`.env.prod` is git-ignored and only read by Compose on your machine. The
Postgres password takes effect when the database volume is first created.

## 4. Deploy

```sh
docker --context dispatch-demo compose -f docker-compose.yml -f docker-compose.prod.yml --env-file .env.prod up -d --build --wait
```

Load the demo day once; from then on the worker reloads it every morning after
04:00 Istanbul time:

```sh
docker --context dispatch-demo compose -f docker-compose.yml -f docker-compose.prod.yml --env-file .env.prod run --rm migrate python -m dispatch_engine.demo reset
```

Always pass both compose files: the base file on its own is the development
stack (published database ports, development credentials).

## 5. Check

```sh
curl https://203-0-113-10.sslip.io/health     # 200
curl https://203-0-113-10.sslip.io/ready      # 200: Postgres and Redis reachable
curl https://203-0-113-10.sslip.io/v1/jobs    # 401
```

Then open `https://203-0-113-10.sslip.io` and sign in with one of the demo
accounts listed on the sign-in page.

## Operating it

The commands below take the same prefix as step 4,
`docker --context dispatch-demo compose -f docker-compose.yml -f docker-compose.prod.yml --env-file .env.prod`.

- **Update:** pull both repositories and run the deploy command again.
  Migrations run before the API starts.
- **Logs:** `… logs -f api worker caddy`
- **Reload the demo now:**
  `curl -X POST https://203-0-113-10.sslip.io/v1/admin/demo/reset -H "X-API-Key: <API_KEY>"`
- **A real account** (an admin, for instance):
  `… run --rm migrate python -m dispatch_engine.admin create-account --email you@example.com --name "You" --role admin`
  (asks for the password).

## Tearing it down

Delete the server and its firewall in the Hetzner Console: billing stops and the
data goes with the server. Then remove the local context:
`docker context rm dispatch-demo`.

## Limits of this setup

- One server and one Redis: no failover. Postgres is the source of truth, so a
  Redis restart loses no runs; batch dispatch pauses until it is back, and rate
  limits are counted per API process meanwhile.
- No backups: the demo reloads every day. A pilot would add Hetzner's server
  backups or a nightly `pg_dump` to object storage.
- Deploys are manual, from a workstation; there is no CI/CD to production.
