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

The server keeps a checkout of both repositories (the UI inside the backend's
folder, as in development) and the only copy of `.env.prod`. When CI passes on
`main`, the `deploy` job connects over SSH with a key that the server restricts
to a single command, [`deploy/deploy.sh`](../deploy/deploy.sh), and passes the
repository and the commit CI tested. The script checks that the commit is on
`main` and not older than what already runs (CI runs can finish out of order),
checks it out, rebuilds the images on the server and restarts what changed. A
lock keeps the two repositories from deploying at the same time.

GitHub therefore holds no application secret: only a key that can do nothing
but ask for a deploy.

## The server

Any Ubuntu 24.04 machine, x86 or Arm, with at least 2 GB of memory. The stack
uses about 0.5 GB when idle and briefly more while images build.

### Oracle Cloud Always Free (Arm, no cost)

- **Shape:** `VM.Standard.A1.Flex` with **1 OCPU and 2 GB** of memory. Always
  Free covers up to 2 OCPUs and 12 GB in total, but Oracle may reclaim an
  instance whose CPU, network *and* memory use all stay under 20% for a week.
  A quiet demo is under 20% CPU and network, so the memory is what keeps it
  alive: about 0.5 GB of 2 GB in use is above the threshold, while the same
  stack on 12 GB would look idle. Do not use the AMD micro shape (1/8 OCPU,
  1 GB): it is too small to build the images.
- **Image:** Canonical Ubuntu 24.04 (the Arm build is picked with the shape).
- **Region:** Always Free resources live in the home region chosen at sign-up.
  If it answers "Out of host capacity", try the other availability domains, or
  again later.
- **Network:** a public subnet and a public IPv4 address. In the subnet's
  security list, add ingress rules from `0.0.0.0/0` for TCP 80, TCP 443 and
  UDP 443. Oracle's Ubuntu images also have a host firewall; step 1 opens it.

### Hetzner Cloud (about €6 a month)

A CX23 (or the Arm CAX11) with the *Docker CE* app image and a firewall that
allows TCP 22, 80, 443 and UDP 443. Log in as `root` instead of `ubuntu` below
and skip the Oracle-only steps.

## 1. Prepare the server (once)

```sh
ssh ubuntu@203.0.113.10                  # your server's address
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
# 2 GB of swap, so an image build never runs out of memory
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

Oracle only, open the host firewall for HTTP and HTTPS:

```sh
sudo iptables -I INPUT 6 -p tcp -m multiport --dports 80,443 -m state --state NEW -j ACCEPT
sudo iptables -I INPUT 6 -p udp --dport 443 -m state --state NEW -j ACCEPT
sudo netfilter-persistent save
```

Log out and back in, so the `docker` group applies.

## 2. Get the code

```sh
git clone https://github.com/aysegultulumtas/dispatch_engine.git ~/dispatch_engine
```

The UI goes inside it as `dispatch-helper-ui`. A public repository clones the
same way over HTTPS. A private one needs a read-only deploy key:

```sh
ssh-keygen -t ed25519 -N "" -f ~/.ssh/ui_repo -C dispatch-server
cat ~/.ssh/ui_repo.pub
```

Add that line in GitHub under *dispatch-helper-ui → Settings → Deploy keys →
Add deploy key* (leave write access off), then:

```sh
GIT_SSH_COMMAND="ssh -i ~/.ssh/ui_repo -o IdentitiesOnly=yes" \
  git clone git@github.com:aysegultulumtas/dispatch-helper-ui.git ~/dispatch_engine/dispatch-helper-ui
git -C ~/dispatch_engine/dispatch-helper-ui config core.sshCommand "ssh -i ~/.ssh/ui_repo -o IdentitiesOnly=yes"
```

## 3. Secrets

```sh
cd ~/dispatch_engine
cp .env.prod.example .env.prod
openssl rand -hex 32                     # run twice: API_KEY, POSTGRES_PASSWORD
nano .env.prod
```

- `SITE_ADDRESS`: the server's IPv4 with dashes under sslip.io, e.g.
  `203-0-113-10.sslip.io` (it resolves to that address; Caddy obtains the
  certificate for it), or your own domain with an A record to the server.
- `API_KEY`, `POSTGRES_PASSWORD`: the two random values.

`.env.prod` is git-ignored and never leaves the server. The Postgres password
takes effect when the database volume is first created.

## 4. First start

```sh
deploy/deploy.sh
docker compose -f docker-compose.yml -f docker-compose.prod.yml --env-file .env.prod \
  run --rm migrate python -m dispatch_engine.demo reset
```

The first build takes a few minutes. The second command loads the demo day
once; from then on the worker reloads it every morning after 04:00 Istanbul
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
jobs*): the `deploy` job ends with `running: backend <sha>, ui <sha>`. Until
the secrets exist the job only prints that there is nothing to deploy to.

## Operating it

Run these on the server, in `~/dispatch_engine`, with the prefix
`docker compose -f docker-compose.yml -f docker-compose.prod.yml --env-file .env.prod`:

- **Logs:** `… logs -f api worker caddy`
- **A real account** (an admin, for instance):
  `… run --rm migrate python -m dispatch_engine.admin create-account --email you@example.com --name "You" --role admin`
  (asks for the password).

And from anywhere:

- **Reload the demo now:**
  `curl -X POST https://203-0-113-10.sslip.io/v1/admin/demo/reset -H "X-API-Key: <API_KEY>"`
- **Redeploy:** re-run the CI workflow of the latest commit on `main`.
  After editing `.env.prod`, run `deploy/deploy.sh` on the server.

## Tearing it down

Terminate the instance (Oracle: together with its boot volume) or delete the
server (Hetzner), and delete the `DEPLOY_*` secrets from both repositories.
The data goes with the server.

## Limits of this setup

- One server and one Redis: no failover. Postgres is the source of truth, so a
  Redis restart loses no runs; batch dispatch pauses until it is back, and rate
  limits are counted per API process meanwhile.
- No backups: the demo reloads every day. A pilot would add volume backups or a
  nightly `pg_dump` to object storage.
- Images build on the server itself, so a deploy takes a few minutes and the
  server needs the swap above. A pilot would build in CI and push to a
  registry.
- On Oracle's Always Free tier, capacity is not guaranteed and an instance that
  looks idle for a week may be reclaimed (see the sizing above).
