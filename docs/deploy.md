# Deploying the demo

One Linux server runs the whole stack with Docker Compose: the same
`docker-compose.yml` as local development, plus `docker-compose.prod.yml`,
which closes every port except Caddy's 80/443, adds the UI and Caddy, and
takes its secrets from `.env.prod`. After that, GitHub Actions deploys every
commit on `main` that passes CI, in either repository.

```
browser ──HTTPS──► Caddy ──/v1, /health, /ready, /docs──► api ──► Postgres
                     │                                     │
                     └──everything else──► ui (Node SSR)   Redis ◄── worker
```

The UI and the API share one origin, so the session cookie is first-party in
every browser (Safari and iOS included), and no CORS is involved.

## How a deploy works

CI builds the API and UI images and pushes them to `ghcr.io` tagged with the
commit (the server is too small to build them). The server keeps a checkout of
the backend repository (for the compose files and the script) and the only copy
of `.env.prod`; the private UI repository is not cloned at all. When the image is
pushed, the `deploy` job connects over SSH with a key that the server restricts
to a single command, [`deploy/deploy.sh`](../deploy/deploy.sh), and passes the
repository and the commit CI tested. For the backend the script checks that the
commit is on `main` and not older than what already runs, then checks it out;
for both it records the tag in `.deploy.env`, pulls the images and restarts what
changed. A lock keeps the two repositories from deploying at the same time.

GitHub therefore holds no application secret: only a key that can do nothing
but ask for a deploy.

## The server

Any Ubuntu 24.04 machine, x86 or Arm. The stack uses about 0.5 GB when idle, so
2 GB is comfortable and 1 GB works with the swap below (images are pulled, not
built, so nothing heavy runs on the server).

### Oracle Cloud Always Free (Arm, no cost)

- **Shape:** `VM.Standard.A1.Flex` with **1 OCPU and 2 GB** of memory. Always
  Free covers up to 2 OCPUs and 12 GB in total, but Oracle may reclaim an
  instance whose CPU, network *and* memory use all stay under 20% for a week.
  A quiet demo is under 20% CPU and network, so the memory is what keeps it
  alive: about 0.5 GB of 2 GB in use is above the threshold, while the same
  stack on 12 GB would look idle.
- **Image:** Canonical Ubuntu 24.04 (the Arm build is picked with the shape).
- **Region:** Always Free resources live in the home region chosen at sign-up.
  If it answers "Out of host capacity", try the other availability domains, or
  again later.
- **Network:** a public subnet and a public IPv4 address. In the subnet's
  security list, add ingress rules from `0.0.0.0/0` for TCP 80, TCP 443 and
  UDP 443. Oracle's Ubuntu images also have a host firewall; step 1 opens it.

### Oracle Cloud Always Free (AMD micro, no cost)

When the Arm shape has no capacity: `VM.Standard.E2.1.Micro` (1/8 OCPU, 1 GB),
Canonical Ubuntu 24.04, same network settings. Each account gets two. Oracle may
reclaim one whose CPU *and* network use both stay under 20% for a week, so watch
a quiet server. With 1 GB, use a 4 GB swap file in step 1; expect the batch
optimizer to be slow while it runs.

On Oracle's Ubuntu images do not use `ufw`: Oracle warns that editing the rules
with it can stop the instance from booting. Step 1 uses `iptables`.

### Hetzner Cloud (about €6 a month)

A CX23 (or the Arm CAX11) with the *Docker CE* app image and a firewall that
allows TCP 22, 80, 443 and UDP 443. Log in as `root` instead of `ubuntu` below
and skip the Oracle-only steps.

## 1. Prepare the server (once)

```sh
ssh ubuntu@203.0.113.10                  # your server's address
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
# swap (2G; 4G on a 1 GB machine), so a memory spike never kills a container
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

Oracle only, open the host firewall for HTTP and HTTPS:

```sh
n=$(sudo iptables -L INPUT -n --line-numbers | awk '$2=="REJECT"{print $1; exit}')  # insert above the REJECT rule
sudo iptables -I INPUT "$n" -p tcp -m multiport --dports 80,443 -m state --state NEW -j ACCEPT
sudo iptables -I INPUT "$n" -p udp --dport 443 -m state --state NEW -j ACCEPT
sudo netfilter-persistent save
```

Log out and back in, so the `docker` group applies.

## 2. Get the code

```sh
git clone https://github.com/aysegultulumtas/dispatch_engine.git ~/dispatch_engine
```

Then let the server pull the images CI pushed. The backend package is public
once you set it so (*GitHub → your profile → Packages → dispatch-engine →
Package settings → Change visibility*). The UI image comes from a private
repository, so its package stays private and the server signs in to read it,
with a token that can only read packages (*GitHub → Settings → Developer
settings → Personal access tokens (classic) → scope `read:packages`*):

```sh
docker login ghcr.io -u aysegultulumtas      # paste the token when asked
```

## 3. Secrets

```sh
cd ~/dispatch_engine
cp .env.prod.example .env.prod
openssl rand -hex 32                     # run twice: API_KEY, POSTGRES_PASSWORD
nano .env.prod
chmod 600 .env.prod                      # the secrets are for you alone
```

- `SITE_ADDRESS`: the server's IPv4 with dashes under sslip.io, e.g.
  `203-0-113-10.sslip.io` (it resolves to that address; Caddy obtains the
  certificate for it), or your own domain with an A record to the server.
- `API_KEY`, `POSTGRES_PASSWORD`: the two random values.

`.env.prod` is git-ignored and never leaves the server. The Postgres password
takes effect when the database volume is first created.

## 4. First start

```sh
deploy/deploy.sh                         # pulls the images tagged `main`
deploy/compose.sh run --rm migrate python -m dispatch_engine.demo reset
```

The first pull takes a minute or two. The second command loads the demo day
once; from then on the worker reloads it after 04:00 and after 13:00 Istanbul
time. Then:

```sh
curl https://203-0-113-10.sslip.io/health     # 200
curl https://203-0-113-10.sslip.io/v1/jobs    # 401
```

and `https://203-0-113-10.sslip.io` shows the sign-in page with the demo
accounts.

## 5. Deploy from GitHub

On the server, create the key GitHub Actions will use and allow it to run the
deploy script and nothing else (`restrict` also turns off port forwarding and
terminals):

```sh
ssh-keygen -t ed25519 -N "" -f ~/github-deploy -C github-actions
echo "command=\"$HOME/dispatch_engine/deploy/deploy.sh\",restrict $(cat ~/github-deploy.pub)" >> ~/.ssh/authorized_keys
cat ~/github-deploy                                                 # DEPLOY_SSH_KEY
echo "203.0.113.10 $(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"  # DEPLOY_KNOWN_HOSTS
```

In **both** repositories, under *Settings → Secrets and variables → Actions →
New repository secret*, add:

| Secret               | Value                                                       |
| -------------------- | ----------------------------------------------------------- |
| `DEPLOY_HOST`        | `ubuntu@203.0.113.10`                                       |
| `DEPLOY_SSH_KEY`     | the whole private key printed above, BEGIN and END lines included |
| `DEPLOY_KNOWN_HOSTS` | the line printed last, which pins the server's identity     |

Then delete the key files from the server; the public half is already in
`authorized_keys`:

```sh
rm ~/github-deploy ~/github-deploy.pub
```

To try it, re-run the latest CI workflow on `main` (*Actions → CI → Re-run all
jobs*): the `deploy` job ends with `running: BACKEND_TAG=<sha> UI_TAG=<sha>`. Until
the secrets exist the job only prints that there is nothing to deploy to.

## Operating it

Run these on the server, in `~/dispatch_engine`. `deploy/compose.sh` is
`docker compose` with both files, `.env.prod` and the pinned image tags.

- **Logs:** `deploy/compose.sh logs -f api worker caddy`. Each service keeps at
  most 50 MB, and a container recreated by a deploy starts with an empty log.
- **A real account** (an admin, for instance):
  `deploy/compose.sh run --rm migrate python -m dispatch_engine.admin create-account --email you@example.com --name "You" --role admin`
  (asks for the password). Dispatchers create technicians' sign-ins in the UI.
  `reset-password --email` and `disable-account --email` (same command line)
  handle a forgotten password or someone who left; both end their sessions.
- **Backups:** the `backup` service dumps the database at start and daily into
  its volume and keeps 14 days. `deploy/compose.sh exec backup ls /backups`
  lists them and `deploy/compose.sh logs backup` shows the last one written.
  To go back to one:
  `deploy/compose.sh exec -T backup cat /backups/<file>.dump | deploy/restore.sh`.
  The database it replaces is kept under another name.

And from anywhere:

- **Reload the demo now:**
  `curl -X POST https://203-0-113-10.sslip.io/v1/admin/demo/reset -H "X-API-Key: <API_KEY>"`
- **Redeploy:** re-run the CI workflow of the latest commit on `main`.
  After editing `.env.prod`, run `deploy/deploy.sh` on the server.

## A pilot with real data

A firm's data goes on a server of its own, never on the demo. Set it up with
steps 1 to 3, then differ as follows.

**Start it pinned, and empty.** Use the commit the demo already runs, and do not
load the demo (the command refuses a database that has accounts or data):

```sh
git checkout --detach <backend commit sha>   # deploy.sh only ever moves forward
deploy/deploy.sh backend <backend commit sha>
deploy/deploy.sh ui <ui commit sha>
deploy/compose.sh run --rm migrate python -m dispatch_engine.admin create-account \
  --email you@your-domain --name "You" --role admin
deploy/compose.sh run --rm migrate python -m dispatch_engine.admin create-account \
  --email planner@their-domain --name "Planner" --role dispatcher
```

The sign-in page then lists no demo accounts, and the board opens on today.

**Updates happen when you say so.** Leave the server out of the `DEPLOY_*`
secrets; nothing reaches it on its own. Once a change has run on the demo:

```sh
deploy/compose.sh restart backup          # a dump from just before the update
deploy/compose.sh logs --no-color > ~/logs-$(date +%F).txt
deploy/deploy.sh backend <sha>
deploy/deploy.sh ui <sha>
```

`deploy.sh` never moves the backend back. To undo an update, check out the old
commit (`git checkout --detach <sha>`), set the two old tags in `.deploy.env`
and restore the dump taken before the update (*Backups* above).

**Copies off the server.** The copy is encrypted to a key pair that only you
hold. Make it once, on your own computer (Git Bash on Windows):

```sh
mkdir -p ~/dispatch-backups && cd ~/dispatch-backups
MSYS_NO_PATHCONV=1 openssl req -x509 -newkey rsa:3072 -sha256 -days 3650 \
  -subj /CN=dispatch-backup -keyout backup-key.pem -out backup-cert.pem
```

It asks for a passphrase. Keep `backup-key.pem` and the passphrase somewhere
else too: without them the copies cannot be read. Then, daily, from a checkout
of this repository:

```sh
deploy/pull-backup.sh ubuntu@203.0.113.20
```

It saves the newest dump, keeps 30 days and fails if the server has written no
dump for 26 hours. The copies hold personal data: keep the directory out of
cloud-synced folders.

**Losing the server.** Set up a new one (steps 1 to 3, the checkout and the two
`deploy.sh` lines), then from your computer:

```sh
cd ~/dispatch-backups
openssl cms -decrypt -binary -inform DER -in dispatch-<date>.dump.cms \
  -inkey backup-key.pem | ssh ubuntu@203.0.113.20 sh dispatch_engine/deploy/restore.sh
```

Accounts come back with the data. Everyone should reload the page afterwards.
A dump from before a customer's erasure brings their records back: erase them
again (below). Drop the `dispatch_before_*` database a restore keeps once you
are sure of the restore.

**A customer asks, or the firm leaves.** `export` writes CSV files in a zip to
its output: everything, or with `--phone`/`--name` one person's records.
`erase-person` lists a person's records and, with `--yes`, anonymizes them
(it refuses while they have unfinished jobs, and warns when completed visits
are less than three years old, which the service regulation may require
keeping). Write the zip on the server and copy it from there; redirecting
`ssh` output in Windows PowerShell 5.1 corrupts binary files.

```sh
(umask 077; deploy/compose.sh run --rm -T migrate python -m dispatch_engine.admin export > ~/export.zip)
deploy/compose.sh run --rm -T migrate python -m dispatch_engine.admin erase-person --phone "0532 111 22 33"
```

When a firm leaves, hand over the export, then `deploy/compose.sh down -v`
(database and the server's dumps), delete the server and your own copies.

**Watching it.** Point an uptime check at `https://<site>/ready` (it fails when
the database or Redis is down). To look for trouble:

```sh
deploy/compose.sh ps
deploy/compose.sh logs --since 24h api worker | grep -E '"level": "(warning|error|critical)"|"status": 5'
deploy/compose.sh logs --tail 3 backup
```

## Tearing it down

Terminate the instance (Oracle: together with its boot volume) or delete the
server (Hetzner), and delete the `DEPLOY_*` secrets from both repositories.
The data goes with the server.

## Limits of this setup

- One server and one Redis: no failover. Postgres is the source of truth, so a
  Redis restart loses no runs; batch dispatch pauses until it is back, and rate
  limits are counted per API process meanwhile.
- Backups stay on the server's own disk unless you copy them off
  (`deploy/pull-backup.sh`).
- The server pulls images from `ghcr.io`, so a deploy needs the registry to be
  up and the UI package's read token not to expire.
- On Oracle's Always Free tier, Arm capacity is not guaranteed and an Arm
  instance that looks idle for a week may be reclaimed (see the sizing above).
