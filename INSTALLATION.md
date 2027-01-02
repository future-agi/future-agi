# Installation

How to run Future AGI on your own infrastructure: the deployment modes, what
each one needs, and how to fix what goes wrong on first boot.

If you just want to try it on your laptop, jump to [Quick start](#quick-start).

| Reference                                                                                                  | What it covers                                                                          |
| ---------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| [Configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)            | Every environment variable: default, which setup reads it, what breaks when it is wrong |
| [Telemetry and outbound connections](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry) | Exactly what an install sends to Future AGI, and every other outbound connection        |
| [Container images](https://docs.futureagi.com/docs/self-hosting/images)                                    | The container images: tags, sizes, users, health checks, verifying one                  |
| [deploy/helm/futureagi](deploy/helm/futureagi/README.md)                                                   | The Helm chart (Distributed on Kubernetes)                                              |
| [deploy/README.md](deploy/README.md)                                                                       | Production on Docker Compose                                                            |
| [Local development](https://docs.futureagi.com/docs/self-hosting/development)                              | Working on the code with hot reload                                                     |

---

## Contents

- [Quick start](#quick-start)
- [Prerequisites](#prerequisites)
  - [Download size](#download-size)
- [Deployment modes](#deployment-modes)
  - [Standalone (default)](#standalone-default)
  - [Distributed (at scale)](#distributed-at-scale)
  - [Helm (Distributed on Kubernetes)](#helm-distributed-on-kubernetes)
  - [Development (hot reload)](#development-hot-reload)
  - [Frontend only](#frontend-only)
  - [Installing a branch from source](#installing-a-branch-from-source)
  - [Switching between Standalone and Distributed](#switching-between-standalone-and-distributed)
- [Optional feature extras](#optional-feature-extras)
  - [Omega gateway and Console (optional)](#omega-gateway-and-console-optional)
- [Configuration](#configuration)
  - [Secrets that must be changed](#secrets-that-must-be-changed)
  - [The Django admin](#the-django-admin)
  - [Ports reference](#ports-reference)
- [Telemetry and outbound connections](#telemetry-and-outbound-connections)
- [Services and what they do](#services-and-what-they-do)
- [Sandboxes on Omega EE (optional)](#sandboxes-on-omega-ee-optional)
- [Configuring LLM providers](#configuring-llm-providers)
- [Provision the dedicated deployments engine (optional)](#provision-the-dedicated-deployments-engine-optional)
- [Email](#email)
- [Upgrading](#upgrading)
  - [Upgrading to this release](#upgrading-to-this-release)
  - [Automatic updates (opt-in)](#automatic-updates-opt-in)
- [Backups](#backups)
- [Troubleshooting](#troubleshooting)
- [Production hardening](#production-hardening)

---

## Quick start

macOS / Linux / WSL:

```bash
git clone https://github.com/future-agi/future-agi.git
cd future-agi
./bin/install
```

Windows (PowerShell):

```powershell
git clone https://github.com/future-agi/future-agi.git
cd future-agi
.\bin\install.ps1
```

This installs the **Standalone** setup: four containers (the app, the code
executor, Postgres and ClickHouse) from images published on Docker Hub, about
1.1 GB to download. Give Docker 2 CPUs and 4 GB of memory (3 GB is the minimum). For one container
per service, run `./bin/install --distributed` instead; see
[Deployment modes](#deployment-modes). Choose before you add data: there is
no supported way to move a Standalone install's data to Distributed or Helm
later (see [Switching](#switching-between-standalone-and-distributed)). On a
branch other than `main`, add `--from-source`; see
[Installing a branch from source](#installing-a-branch-from-source).

`bin/install` does five things:

1. Copies `.env.example` to `.env` if missing, generates the secrets of a fresh
   install (see [Secrets](#secrets-that-must-be-changed)) and records the
   setup. Nothing else in `.env` is required for a local install. On Linux and
   macOS, `.env` is kept private (`0600`); if `.env` is a symlink, re-running
   the installer replaces the link itself with a private regular file
   containing the preserved values rather than following the symlink target.
2. Checks the host ports, the Docker VM's memory, CPUs and architecture, and
   that Docker can see the checkout.
3. Pulls the images, or builds them with `--from-source`.
4. Starts the stack with `docker compose up -d`.
5. Waits until the API (`http://localhost:8000/health/`) and, in Standalone,
   the UI (`http://localhost:3000`) answer, then creates the first account it
   asked you for. Before asking for that account's email, it shows what
   [deployment telemetry](#telemetry-and-outbound-connections) sends and how
   to opt out.

The first boot sets up the databases and typically takes 10–15 minutes (on a slow or busy
host, its migrations alone can take over half an hour). In Standalone,
<http://localhost:3000> meanwhile shows a **Future AGI is starting** page with the
current phase, and the API answers `503` with
`{"status": "starting", "phase": "..."}`. `docker compose logs -f app` starts
with a summary of the configuration (setup, version, URLs, which integrations
are on, telemetry) and ends with `Future AGI is ready in ...`.

In Distributed, the schema migrations run in the one-shot
`postgres-schema-bootstrap` job before the app services start. The installer
prints a progress line at least once a minute while they run and waits up to
`INSTALL_MIGRATION_TIMEOUT_SECONDS` (default 14400, 4 hours; 600 to 86400) set
in `.env`; once they finish, the rest of the stack has 20 minutes to report
healthy. If the limit passes, the installer stops waiting but the migrations
keep running: follow them with `docker compose logs -f postgres-schema-bootstrap`
and run the installer again once that job has exited with code 0.

For production, do not rely on local-only defaults. See [Production hardening](#production-hardening).

Useful flags:

| Flag                   | What it does                                                                                                                                                                                                                                                                                                                                             |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--distributed`        | Install the Distributed setup (`docker-compose.distributed.yml`). Recorded in `.env`, so later runs keep it. Refused for a project that already holds a Standalone install.                                                                                                                                                                              |
| `--from-source`        | Build the images from this checkout instead of pulling them. See [Installing a branch from source](#installing-a-branch-from-source).                                                                                                                                                                                                                    |
| `--force`              | Continue past a failed preflight check (Docker memory, path visibility, architecture).                                                                                                                                                                                                                                                                   |
| `--skip-user-creation` | Skip the first-account prompt. Run the `create_user` command later.                                                                                                                                                                                                                                                                                      |
| `--no-up`              | Write `.env` only; don't start the stack.                                                                                                                                                                                                                                                                                                                |
| `--wipe-volumes`       | Stop this project and delete its volumes, then install fresh. **Deletes data.** The setup stays the same unless you also pass `--distributed`.                                                                                                                                                                                                           |
| `--new-instance`       | Next to an existing install, start an isolated copy (`futureagi-2`, ...) instead.                                                                                                                                                                                                                                                                        |
| `-y`                   | Non-interactive. Reads `FAGI_ADMIN_EMAIL`, `FAGI_ADMIN_NAME` and `FAGI_ADMIN_PASSWORD` for the first account.                                                                                                                                                                                                                                            |
| `--auto-update MODE`   | After the stack is ready, opt in once to automatic updates: `apply`, `download` or `notify` (Standalone with published images only; refused with `--no-up`, `--from-source` and `--distributed`). Runs `./bin/update setup --mode MODE --yes`. See [Automatic updates](#automatic-updates-opt-in).                                                       |
| `--no-telemetry`       | Writes the opt-out, `FUTURE_AGI_TELEMETRY_DISABLED=true`, to `.env` before anything starts. Containers that read it send nothing; running containers keep their settings until they are recreated. The installer warns when the configuration Docker Compose will use does not turn telemetry off. See [Telemetry](#telemetry-and-outbound-connections). |

On Windows, `.\bin\install.ps1` takes the same options as `-Distributed`,
`-FromSource`, `-Force`, `-SkipUserCreation`, `-NoUp`, `-WipeVolumes`,
`-NonInteractive` and `-NoTelemetry`.

`bin/install` exits `1` when the stack came up but your first account could not
be created, so an unattended run fails loudly instead of pointing you at a login
you cannot use. Skipping account creation still exits `0`. It exits `3` when the stack is up but an
automatic-update opt-in could not be completed.

When the installer prints **Future AGI is up**, it lists the next steps and:

- **UI**: <http://localhost:3000>, on a new install this machine only (`FI_UI_BIND=127.0.0.1`)
- **API**: <http://localhost:8000>
- **Traces** (OTLP/HTTP): <http://localhost:4318>, this machine only (or
  `FI_COLLECTOR_PUBLIC_URL` when you set one)
- **LLM gateway**: <http://localhost:8090>, on a new install this machine only (`FI_GATEWAY_BIND=127.0.0.1`)

To open the UI from another device, see
[Opening the UI from another machine](#opening-the-ui-from-another-machine).

### Create your first account

If you skipped the prompt at install time, create the account from the command
line. The service is `app` in Standalone and `backend` in Distributed:

```bash
docker compose exec --user 10001 app python manage.py create_user       # Standalone
docker compose exec backend python manage.py create_user   # Distributed
```

You are asked for your email, full name and password. Then sign in at
<http://localhost:3000>. To pass them non-interactively, pipe the password in
instead of putting it on the command line, where every process in the
container (in Standalone, code evals too) can read it:

```bash
printf '%s\n' "$PASSWORD" | docker compose exec --user 10001 -T app python manage.py create_user \
  --email you@example.com \
  --name "Your Name"
```

On Helm: `kubectl -n futureagi exec -it deploy/futureagi-backend -c backend -- python manage.py create_user`.

#### Bootstrap a rollout operator without SQL or `manage.py shell`

Under `ENV_TYPE=production` and `NO_STARTUP_DB_MUTATIONS=true`, interactive
`manage.py shell` is refused, except for the self-hosted break-glass recovery
shell described below. Use the management commands
`create_user` (records an audit entry for `--staff`/`--superuser` grants)
and `omega_rollout` (records rollout audit entries) instead (no direct SQL needed):

```bash
# 1. Create an active superuser approver and a rollout operator account:
printf '%s\n' "$APPROVER_PASS" | docker compose exec --user 10001 -T app python manage.py create_user \
  --email approver@example.com --name "Approver" --superuser
printf '%s\n' "$OPERATOR_PASS" | docker compose exec --user 10001 -T app python manage.py create_user \
  --email operator@example.com --name "Operator"

# 2. Grant rollout-operator permission (names an approving superuser via --by != --email; recorded as supplied, not independently verified):
docker compose exec --user 10001 -T app python manage.py omega_rollout grant-operator \
  --email operator@example.com --by approver@example.com --reason "initial rollout operator"

# 3. Inspect rollout state or change admission:
docker compose exec --user 10001 -T app python manage.py omega_rollout status
docker compose exec --user 10001 -T app python manage.py omega_rollout allow all \
  --org <org-uuid> --cohort staff --actor operator@example.com --reason "self-host admission"
```

If you need a break-glass self-hosted recovery shell under `ENV_TYPE=production` (never allowed on Cloud and never configured on running app/worker services):

```bash
docker compose exec --user 10001 -T -e NO_STARTUP_DB_MUTATIONS=false -e ALLOW_OPERATOR_SHELL=true app python manage.py shell
```

> **Security warning (`--staff` & `ADMIN_REQUIRE_2FA`):** `--staff` grants Django admin and SOS user-impersonation access (`is_staff=True`). Reserve `--staff` strictly for break-glass/support operators rather than ordinary rollout operators, and set `ADMIN_REQUIRE_2FA=true` in production so every privileged admin/staff session requires two-factor authentication.

### Reset a password

With [email](#email) configured, "Forgot password" on the sign-in page emails
a reset link. It answers the same whether or not the address has an account.

Without email, "Forgot password" answers with the command an administrator
runs to set a new password:

```bash
docker compose exec --user 10001 app python manage.py reset_password --email you@example.com       # Standalone
docker compose exec backend python manage.py reset_password --email you@example.com   # Distributed
kubectl -n futureagi exec -it deploy/futureagi-backend -c backend -- \
  python manage.py reset_password --email you@example.com                             # Helm
```

You are asked for the new password. To supply it non-interactively, pipe it
in as for `create_user`:

```bash
printf '%s\n' "$PASSWORD" | docker compose exec --user 10001 -T app python manage.py reset_password --email you@example.com
```

Any session already signed in as that account is signed out.

**In the browser**, as an alternative: set `OSS_RETURN_PASSWORD_RESET_LINK=true`
in `.env` and run `docker compose up -d`. "Forgot password" then returns the
reset link in its response, email or not, and takes the user straight to the
set-password screen. `./bin/install` warns while `.env` sets it, and
Standalone's start-up summary (`docker compose logs app`) marks it UNSAFE.

> Only turn this on where reaching the instance already implies full trust, such
> as a laptop install or a host behind a VPN with no other tenants. The endpoint
> takes no authentication, so anyone who can reach it can request a link for
> **any** address and take over that account. Leave it off on anything
> internet-facing and use the command above.

Team invites work without email too: the invite dialog returns a link for each
invitee for you to share. To have them emailed, see [Email](#email).

Public sign-up closes once the first account exists, so everyone else comes in
by invite. `SIGNUP_MODE=open` in `.env`, followed by `docker compose up -d`
(Helm: `config.extraEnv.SIGNUP_MODE`), opens sign-up again, the page and the API,
to anyone who can reach it. "Create an account" on the sign-in page leads there.
Everyone who signs up there gets an organization of their own; to work together
in yours, invite them.

### Stop, start and remove

| To...                                                                             | Run                                                                                                                                                            |
| --------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Stop, keeping the data                                                            | `docker compose down` (or `./bin/uninstall`)                                                                                                                   |
| Start again                                                                       | `docker compose up -d`                                                                                                                                         |
| Delete all data                                                                   | `./bin/uninstall --wipe-data` (or `docker compose down -v`)                                                                                                    |
| Remove the install: containers, volumes, `.env` and the Future AGI images it uses | `./bin/uninstall --purge`. Images built by `--from-source` are shared by every checkout on the machine, so it asks about them separately, and `-y` keeps them. |

Data lives in named Docker volumes and survives restarts and upgrades.

### Without the installer

```bash
cp .env.example .env
# First set the secrets and, on Linux with AppArmor, load the sandbox profile (both below).
docker compose up -d                              # Standalone
```

For Distributed, uncomment `COMPOSE_FILE=docker-compose.distributed.yml` in
`.env` first, or pass `-f docker-compose.distributed.yml` to every command.

Only `./bin/install` generates secrets. When you copy the file by hand, set the
keys listed under [Generated by the installer](https://docs.futureagi.com/docs/self-hosting/configuration/reference#1-generated-by-the-installer)
before the first `docker compose up`; otherwise the stack runs on defaults that
are published in this repository (`MINIO_ROOT_PASSWORD` even arrives as the
literal placeholder `CHANGEME-set-by-bin-install`), and `code-executor` refuses
every code eval until `CODE_EXECUTOR_API_TOKEN` is set.

On a Linux host with AppArmor, also load the profile of `code-executor` before
the first `docker compose up`. Without it Docker cannot start that container,
and in Standalone Compose then does not start the `app` container either:

```bash
sudo bash bin/lib/sandbox-profile.sh --no-recreate
```

---

## Prerequisites

| Requirement          | Standalone                                 | Distributed             | Notes                                                                                                                                                                                                                                                  |
| -------------------- | ------------------------------------------ | ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Docker Engine        | 24.0+                                      | 24.0+                   | Docker Desktop, Colima or OrbStack on macOS and Windows, or Docker Engine on Linux                                                                                                                                                                     |
| Docker Compose       | v2.24+ (except v2.24.1)                    | v2.24+ (except v2.24.1) | `docker compose version` should print v2.x or later. v2.24.1 rejects the production overlay, and `./bin/update` does not run on v2.25.0                                                                                                                |
| CPU                  | 2 vCPU                                     | 4+ vCPU                 |                                                                                                                                                                                                                                                        |
| Docker memory        | 4 GB (3 GB minimum); idles at about 1 GB   | 12–16 GB (6 GB minimum) | The Docker VM's memory, not the host's. `bin/install` measures it                                                                                                                                                                                      |
| Disk                 | 10 GB free                                 | 20 GB free              | Images plus data; data grows from there                                                                                                                                                                                                                |
| Container privileges | not privileged (`NET_ADMIN` init + userns) | same (`code-executor`)  | `code-executor` runs non-privileged (`privileged: false`) using an unprivileged user namespace, init-only `CAP_NET_ADMIN`, and seccomp/AppArmor confinement. Platforms that disallow `NET_ADMIN` or user namespaces (Fargate, Cloud Run) cannot run it |
| Architecture         | `linux/amd64` or `linux/arm64`             | same                    | See the Apple Silicon note below                                                                                                                                                                                                                       |

The optional `ml` profile (model serving) adds a large image and a few GB of
memory once its models load. **Helm** needs Kubernetes 1.27+ and Helm 3.10+
or Helm 4; an evaluation install with bundled datastores wants about 4 CPUs and 8 GiB
free and a default StorageClass. See the
[chart's requirements](deploy/helm/futureagi/README.md#requirements).

On macOS and Windows, Docker runs in a VM, and the stack gets the VM's memory:
Colima starts with 2 GB, Docker Desktop with a share of the host's RAM. Resize
it before installing (Colima: `colima stop && colima start --cpu 2 --memory 4`;
Docker Desktop: Settings → Resources). `bin/install` checks this with a tiny
`busybox` container. Below the minimum it stops with the exact fix (`--force`
continues anyway); below the recommended size it warns. An existing
Distributed install is never blocked: re-running the installer to upgrade it
only warns.

The checkout must be on a path the Docker VM shares, because the stack
bind-mounts config files from it. Colima shares only your home directory, so a
clone under `/tmp` or `/opt` mounts as an empty folder. `bin/install` checks
this too.

**Apple Silicon (M-series) Macs and Linux arm64 hosts (e.g. Graviton):**
releases publish every Future AGI image for `linux/amd64` and `linux/arm64`,
each built natively. The exceptions are the CUDA variant of model serving
(`-gpu` tags) and the voice simulation runner, which are `linux/amd64` only.
Backend images of older releases are `linux/amd64` only, and Docker runs those
under emulation (Rosetta 2 on Docker Desktop 4.16+; `qemu-user-static` on
Linux). That works, but it is slower and the first boot can take 20+ minutes.
`bin/install` warns when this happens. `./bin/install --from-source` always
builds native images.

### Download size

What a fresh install downloads, compressed. Per-image sizes, their budgets and
how to check a release are in [Container images](https://docs.futureagi.com/docs/self-hosting/images#images-at-a-glance).

|                 | Standalone                                                                                                                             | Distributed                                                                                                                                                                                          |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Containers      | 4 (+1 with the optional `ml` profile)                                                                                                  | 31: 22 long-running services and 9 one-shot setup jobs (`COMPOSE_PROFILES=all` adds 10)                                                                                                              |
| First download  | about 1.1 GB: `futureagi/standalone` + `futureagi/code-executor` + `postgres:16` + `clickhouse-server:25.3-alpine`. `ml` adds about 540 MB | the Future AGI images, with the [default backend variant](https://docs.futureagi.com/docs/self-hosting/images#backend-variants), plus Postgres, ClickHouse, Redis, MinIO, Temporal, Kafka and PeerDB |
| Disk for images | about 2.5–3 GB unpacked                                                                                                                | several GB more; keep 20 GB free                                                                                                                                                                     |

Standalone's `futureagi/standalone` is built on the slim backend image
(`futureagi/future-agi:<version>-slim`), while Distributed and Helm run the
feature-complete default one (`futureagi/future-agi:<version>`); see
[Backend variants](https://docs.futureagi.com/docs/self-hosting/images#backend-variants). The two share no backend
layers, so switching between Standalone and Distributed downloads the backend
once more. Serving installs CPU PyTorch unless you pick the `-gpu` tag.
Upgrades download only the layers that changed.

---

## Deployment modes

Three ways to run Future AGI, plus a development overlay. All run the same
application code.

|                                                              | **Standalone** (default)                                                                                                                                             | **Distributed** (at scale)                                                                  | **Helm** (Distributed on Kubernetes)                                                                                                   |
| ------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| Runs on                                                      | One Docker host                                                                                                                                                      | One Docker host                                                                             | A Kubernetes cluster                                                                                                                   |
| Install                                                      | `./bin/install`                                                                                                                                                      | `./bin/install --distributed`                                                               | `helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version X.Y.Z ...`                                                 |
| Files                                                        | `docker-compose.yml`                                                                                                                                                 | `docker-compose.distributed.yml`                                                            | [`deploy/helm/futureagi`](deploy/helm/futureagi/README.md), published signed to GHCR with every release                                |
| Containers                                                   | 4: `app`, `code-executor`, `postgres`, `clickhouse` (+1 with the optional `ml` profile)                                                                              | 31: 22 services and 9 one-shot jobs (`all` profile: +10)                                    | One Deployment per service and a bootstrap Job; datastores external (default) or bundled                                               |
| Hardware                                                     | 2 vCPU, 4 GB (3 GB minimum); idles at about 1 GB                                                                                                                     | 4+ vCPU, 12–16 GB (6 GB minimum)                                                            | Evaluation: about 4 CPUs and 8 GiB free. Production: per service, see [Sizing presets](deploy/helm/futureagi/README.md#sizing-presets) |
| Workflow engine                                              | Temporal dev server (SQLite) inside `app`; the worker runs in the API process                                                                                        | Temporal server on Postgres; one all-queue worker, per-queue workers with the `all` profile | Your Temporal (or a bundled dev server); all-queue worker plus optional per-queue Deployments                                          |
| Postgres → ClickHouse sync                                   | In-process outbox                                                                                                                                                    | PeerDB                                                                                      | In-process outbox                                                                                                                      |
| Observed-attribute suggestions in filters, widgets and tasks | On: the collector writes them directly                                                                                                                               | On: through Kafka                                                                           | On: the collector writes them directly                                                                                                 |
| Model serving                                                | Optional (`ml` profile)                                                                                                                                              | Always on                                                                                   | Optional (`serving.enabled`)                                                                                                           |
| Code-eval sandbox                                            | nsjail `code-executor` container, not privileged, Python and JavaScript. See [Code evals and the sandbox](#code-evals-and-the-sandbox)                               | The same `code-executor` container                                                          | Off by default: code evals are refused until you set `codeExecutor.enabled=true`; not privileged                                       |
| Scaling                                                      | One machine                                                                                                                                                          | Per service, on one machine                                                                 | Per service, with autoscaling                                                                                                          |
| Use it for                                                   | Laptops, evaluation, a small team on one VM (a few people working at once)                                                                                           | High volume on one large host; the [production overlay](deploy/README.md)                   | Production on Kubernetes                                                                                                               |

### Standalone (default)

`docker-compose.yml` runs four containers: the `app` bundle (`futureagi/standalone`,
carrying the Django API with its Temporal worker, Temporal dev server, Redis,
object storage, trace collector, LLM gateway and nginx UI), the non-privileged
`code-executor` (`futureagi/code-executor`), `postgres` and `clickhouse`. Each
start of `app` runs one bootstrap step (migrations when needed, system evals,
the ClickHouse schema, Temporal schedules) before the API opens.

```bash
./bin/install                                    # by hand: see "Without the installer"
docker compose ps
docker compose logs -f app
```

Postgres and ClickHouse publish no host ports. The optional `ml` profile adds
`serving`; set it in `.env` and run `./bin/install` (or `docker compose up -d`)
again:

```bash
COMPOSE_PROFILES=ml               # model serving: embeddings, model-based evals
```

- **`ml`** adds `serving`, the embedding model server behind embedding-based
  evals and knowledge bases (and Error Feed clustering, which needs an
  Enterprise Edition license). Without it those features report
  that model serving is not deployed; everything else works. It needs a few
  more GB of memory once its models load. The image runs PyTorch on the CPU.
  On a host with an NVIDIA GPU, set `SERVING_VERSION=<version>-gpu` in `.env`
  for the CUDA build (`linux/amd64` only, about 3.3 GB) and give the container
  the GPU in a `docker-compose.override.yml`
  (`deploy.resources.reservations.devices`).

To turn `ml` off, remove it from `COMPOSE_PROFILES` in `.env`, run
`docker compose up -d`, then remove its container yourself (`--remove-orphans`
does not count profile containers):

```bash
docker compose --profile ml rm -sf serving              # after turning ml off
```

#### Memory limits per container (optional)

By default the Standalone containers have no memory limit, so on a small host
one busy container can take memory the others need. To give each its own
limit on an 8 GB host, use the tested example
`deploy/docker-compose.memory-limits.standalone.yml` (app 2.5 GB, Postgres
1 GB, ClickHouse 4 GB):

```bash
cp deploy/docker-compose.memory-limits.standalone.yml docker-compose.override.yml
./bin/install                                    # or: docker compose up -d
```

If you already have a `docker-compose.override.yml`, merge the file's three
`mem_limit` lines into it instead. If your `.env` sets `COMPOSE_FILE` (the
installer then reports "Mode: Standalone, with COMPOSE_FILE=..."), Compose does
not load `docker-compose.override.yml`; add the file to that list instead, keeping
the files already in it:

```bash
COMPOSE_FILE=docker-compose.yml:deploy/docker-compose.memory-limits.standalone.yml
```

On native Windows, Compose separates the files with `;` instead of `:`.

ClickHouse sizes its own memory budget to three quarters of its limit. The
values were tested with a fresh install and steady trace ingestion, not with
heavy query loads or large data volumes. If a process is killed for memory,
raise that container's limit. The `app` container restarts a killed process
inside it, so `docker compose ps` alone can miss it; check each container's
memory events instead (cgroup v2, the default on current Docker hosts; on an
older Linux host, `sudo dmesg | grep -i oom`), where an `oom_kill` count above 0
means something was killed:

```bash
docker compose exec app cat /sys/fs/cgroup/memory.events   # also postgres, clickhouse
```

Thanks to @ShauryaaSharma, who proposed per-service limits in #2616.

#### The app container's user

Every program in the `app` container (API, Temporal, Redis, object storage,
nginx, collector, gateway) runs as uid 10001 (`futureagi`), with no Linux
capabilities. `docker-compose.yml` starts the container as root with a few
capabilities only so its entrypoint can hand `/data` to that uid (an install
upgraded from a release that ran as root); it then drops to 10001 for good,
under `no-new-privileges`. Files you bind-mount into it must be readable by
uid 10001: the `GOOGLE_APPLICATION_CREDENTIALS` key file and a custom
`AGENTCC_CONFIG_PATH`. If one is not, the app stops at start with
`[start] /etc/futureagi/secrets/... is not readable by uid 10001`; make the
host file readable to it (`chmod 0644`, or `sudo chown 10001` with mode
`0600`). Run maintenance commands as that user too:
`docker compose exec --user 10001 app ...` (`docker compose run --rm app ...`
drops to it on its own).

#### Code evals and the sandbox

Custom code evals and built-in code-backed evals run user-written Python or
JavaScript in the dedicated `code-executor` container (`futureagi/code-executor`).
Code evaluation never falls back inside the API or worker processes
(`CODE_EXECUTOR_LOCAL_FALLBACK` is ignored and always disabled): if
`code-executor` cannot be reached or is unhealthy, evals fail closed with
`Code executor unavailable`.

Eval code can import any module installed in the `code-executor` image; there is
no separate import allowlist, and the jail described below is the boundary. To
make sure the modules your evals depend on are present, set
`CODE_EVAL_EXTRA_MODULES` (comma-separated module names, for example
`numpy,nltk`) in the `code-executor` service's environment. It does not add or
allow anything: at start the server checks each listed module, logs any that are
missing, and `/health` returns `503` until they are installed in the image, which
also marks the container unhealthy. Evals that do not need them run all the same;
the Helm chart's pod gets ready and is not started again for it.

Besides Python's standard library the image has `numpy`, `pandas`, `scipy`,
`sklearn`, `PIL`, `nltk`, `rouge_score`, `Levenshtein`, `rapidfuzz`, `regex`,
`requests`, `httpx`, `jinja2`, `jsonschema`, `yaml`, `pydantic`, `bs4`, `lxml`,
`json_repair`, `orjson`, `tenacity`, `sqlparse`, `sqlglot`, `openai`,
`anthropic` and `tiktoken`. Up to v1.68, Python code evals on Standalone could
import every package of the app image; the others (for example `django`,
`litellm` or `boto3`) need an executor image of your own: build it `FROM`
`futureagi/code-executor` and select it in a `docker-compose.override.yml`.

`code-executor` runs **without** `privileged: true`: it starts as UID/GID
`65534` with a read-only root filesystem, `cap_drop: [ALL]`, only init-time
`CAP_NET_ADMIN` (dropped with `no_new_privs` before gunicorn starts), a
custom seccomp profile (`deploy/seccomp/fa-code-executor.json`), and an
AppArmor profile (`deploy/apparmor/fa-code-executor` on AppArmor 4.x hosts, or
`deploy/apparmor/fa-code-executor-abi3` on AppArmor 3.x hosts — `./bin/install`
selects the right file based on `apparmor_parser --version`). Each run executes
inside its own unprivileged nsjail user, mount, PID, IPC, UTS and cgroup
namespaces, plus an empty network namespace (`network: "none"`) by default unless
`CODE_EXECUTOR_ALLOW_NETWORK=true`, in which case container init installs an
nftables egress policy allowing only `CODE_EXECUTOR_EGRESS_PORTS` (default
`80,443`) and blocking loopback, RFC1918, link-local, cloud metadata and any
`CODE_EXECUTOR_INTERNAL_CIDRS`. To turn it on, set
`CODE_EXECUTOR_ALLOW_NETWORK=true` in `.env` and run `docker compose up -d`.
The model server (`serving`) is on a private address, so no code eval reaches
it either way. The built-in Embedding Similarity and Semantic List Contains
evals do not need to: the backend calls the model server and scores them
itself. Your own code eval that calls the model server ends with an error that
says so.

When the log of `code-executor` says at its start that it was started by the files of
a release up to v1.68, the images are newer than the Compose files or the chart: run
`git pull`, then `./bin/install`, or upgrade the chart. Until then code evals fail on
a host that restricts user namespaces, such as Ubuntu 23.10 and later.

To give code evals that network, set `CODE_EXECUTOR_ALLOW_NETWORK=true` in
`.env` and run `docker compose up -d`.

Distributed (`docker-compose.distributed.yml`) places `code-executor` on the
dedicated `executor` network alongside only the backend and worker services
that invoke it, keeping Postgres, ClickHouse, Redis, MinIO and Temporal on
`default`; Standalone (`docker-compose.yml`) runs `code-executor` alongside the
stack while every evaluation run executes inside its own isolated namespace and
network policy. Both setups require `CODE_EXECUTOR_API_TOKEN` bearer
authentication on every request (`./bin/install` generates it into `.env`). See
[`deploy/seccomp/README.md`](deploy/seccomp/README.md) for AppArmor/seccomp
host details and opt-outs (note Compose `fa-code-executor-relaxed` keeps
seccomp enabled, whereas Helm `codeExecutor.confinement=relaxed` sets both
AppArmor `unconfined` and seccomp `Unconfined` while staying non-privileged).

#### Sizing and trace throughput

In Standalone mode, `fi-collector` runs with conservative defaults sized for a single shared container:

- `FI_COLLECTOR_GOMEMLIMIT=512MiB` (derives a ~216 MiB ingest byte budget: ~72 MiB wire pool, ~144 MiB work pool)
- `FI_INSERT_CONCURRENCY=3` concurrent ClickHouse inserts
- `FI_INGEST_BATCH_SIZE=5000` max rows per insert batch
- `FI_INGEST_MAX_WAIT=2s` max wait for ingest budget before returning HTTP `503` (`"server busy"`) with `Retry-After: 1`

On an `n2d-standard-32` Standalone host over HTTP/JSON, the default settings sustain roughly **3,200–4,100 spans/s** before shedding bursts with `503 server busy`. Tuned throughput above the default ceiling is unmeasured and depends on host CPU/RAM and ClickHouse write capacity.

To raise the ceiling on larger Standalone hosts, set the following overrides in `.env` and apply them with `docker compose up -d` (note: `docker compose restart` does not reload changed `.env` values):

```bash
FI_COLLECTOR_GOMEMLIMIT=2GiB
FI_INGEST_BUDGET_MIB=768
FI_INSERT_CONCURRENCY=8
FI_INGEST_BATCH_SIZE=5000
FI_INGEST_MAX_WAIT=5s
```

To inspect busy refusals on Standalone, scrape the collector's loopback admin endpoint inside the `app` container using Python (the Standalone image intentionally omits `curl` and `wget`). `/metrics` requires the collector admin bearer token (`FI_COLLECTOR_ADMIN_TOKEN`, generated into `.env` by `./bin/install` and passed into the `app` container; unauthenticated `/metrics` requests fail closed with HTTP `401`, while unauthenticated `/healthz` returns minimal status only):

```bash
docker compose exec app python -c "import os, urllib.request as u; o = u.build_opener(u.ProxyHandler({})); req = u.Request('http://127.0.0.1:9464/metrics', headers={'Authorization': 'Bearer ' + os.environ['FI_COLLECTOR_ADMIN_TOKEN']}); print(o.open(req, timeout=5).read().decode())" | grep -E 'fi_collector_(busy_refusals|ingest_rejected)_total'
docker compose exec app python -c "import os, urllib.request as u; o = u.build_opener(u.ProxyHandler({})); req = u.Request('http://127.0.0.1:9464/healthz', headers={'Authorization': 'Bearer ' + os.environ['FI_COLLECTOR_ADMIN_TOKEN']}); print(o.open(req, timeout=5).read().decode())"
```

### Distributed (at scale)

`docker-compose.distributed.yml` runs every service in its own container:
frontend, backend, an all-queue Temporal worker and the exact-aggregation
worker, agentcc-gateway, serving, code-executor, fi-collector and the
observed-attribute catalog (Kafka and its consumer), Postgres, ClickHouse,
Redis, MinIO, Temporal and PeerDB, plus their one-shot setup jobs.

```bash
./bin/install --distributed
docker compose ps                                # COMPOSE_FILE in .env selects Distributed
docker compose logs -f backend
```

`./bin/install --distributed` writes `COMPOSE_FILE=docker-compose.distributed.yml`
to `.env` (plus `docker-compose.override.yml` when you have one), so later runs
of the installer and plain `docker compose` commands stay on Distributed.
`COMPOSE_PROFILES=all` in `.env` adds the per-queue workers, the Temporal UI
and the PeerDB UI; `workers`, `observability` and `peerdb` add one group each.

The API port listens on all interfaces, and so do the UI and LLM gateway while
`FI_UI_BIND` and `FI_GATEWAY_BIND` are unset. The installer sets both to
`127.0.0.1` in the `.env` of a new install; set them yourself when you start
with a bare `docker compose up -d`. Serving, code-executor and the data stores
bind to `127.0.0.1` (see
[Host ports](https://docs.futureagi.com/docs/self-hosting/configuration/reference#host-ports)). Put a reverse proxy in front for HTTPS in
any non-laptop deployment. For production on Compose, layer the
[production overlay](deploy/README.md) on this file.

`code-executor` runs on its own Compose network, `executor`
(`<project>_executor`), which only the backend and the Temporal workers join
besides it. Temporal and the data stores are only on the default network,
which `code-executor` is not on. By default each nsjail run executes in an
isolated network namespace (`network: "none"`, no outbound network access).
When `CODE_EXECUTOR_ALLOW_NETWORK=true`, container init applies an nftables
egress policy allowing only TCP/UDP DNS to the container's literal resolvers
and TCP `CODE_EXECUTOR_EGRESS_PORTS` (default `80,443`) to public unicast
addresses while blocking loopback, RFC1918, link-local, cloud metadata
(`169.254.0.0/16`), `CODE_EXECUTOR_INTERNAL_CIDRS`, and listeners on `0.0.0.0`
or internal networks. On Linux Docker Engine the loopback-only host ports stay
unreachable from containers; Docker Desktop and Colima add host-gateway routes
(`code-executor` maps `host.docker.internal` and `gateway.docker.internal` to
`127.0.0.1`), so run production on Linux Docker Engine.

Upgrade note: code evals that called `host.docker.internal` (for example a
model server on the host) now reach the `code-executor` container itself and
fail; give them the host's address explicitly if they need it. A service you add
in `docker-compose.override.yml` that sends code evals to `code-executor` must
list `networks: [default, executor]`.

An install made before Standalone existed ran this stack from
`docker-compose.yml`. `./bin/install` recognises one by its volumes (MinIO,
Redis, RabbitMQ, PeerDB, Kafka, collector) or its containers (`backend`,
`worker`, ...), keeps it on Distributed and records `COMPOSE_FILE` for it; see
[Upgrading](#upgrading).

### Helm (Distributed on Kubernetes)

The chart in [`deploy/helm/futureagi`](deploy/helm/futureagi/README.md) runs
the Distributed setup on Kubernetes: one Deployment per service, with the
same images, and a bootstrap Job that migrates and seeds on every install and
upgrade. Postgres changes reach ClickHouse through the outbox, as in
Standalone, so there is no PeerDB. The same chart installs the open-source
and the Enterprise edition.

Every release publishes the chart to GitHub Container Registry as
`oci://ghcr.io/future-agi/charts/futureagi`, version `X.Y.Z` (the platform
release without the `v`). An evaluation install, with every datastore in the
cluster:

```bash
VERSION=X.Y.Z
helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
  --namespace futureagi --create-namespace --timeout 20m \
  -f https://raw.githubusercontent.com/future-agi/future-agi/v$VERSION/deploy/helm/futureagi/examples/bundled.yaml

kubectl -n futureagi port-forward svc/futureagi-frontend 3000:80 &
kubectl -n futureagi port-forward svc/futureagi-backend 8000:8000 &
kubectl -n futureagi port-forward svc/futureagi-fi-collector 4318:4318 &   # traces
kubectl -n futureagi port-forward svc/futureagi-minio 9005:9000 &          # file downloads
kubectl -n futureagi exec -it deploy/futureagi-backend -c backend -- python manage.py create_user
```

Then open <http://localhost:3000>. SDKs on this machine use
`FI_BASE_URL=http://localhost:8000` (the API) and
`FI_TRACES_URL=http://localhost:4318` (the trace collector), as in the README's
Quickstart. `FI_TRACES_URL` needs fi-instrumentation-otel 1.5.0+
(`pip install -U "fi-instrumentation-otel>=1.5.0"`) or @traceai/fi-core 1.4.0+
(`npm install "@traceai/fi-core@^1.4.0"`); with an older SDK, set
`FI_BASE_URL` to the collector URL instead. On Docker Desktop, k3s or OrbStack,
`examples/local.yaml` publishes the same ports on localhost without
port-forwards.

Verify the chart before you install it: it is signed keylessly by the
release workflow and carries a build provenance attestation. The chart
README's [Verify](deploy/helm/futureagi/README.md#verify) section has the
commands.

The registry has no chart for 1.68.0, 1.68.1 and 1.68.2. To run a version
without a chart, install from its checkout, with images built from the same
branch and pushed where the cluster can pull them:

```bash
helm install futureagi deploy/helm/futureagi \
  -f deploy/helm/futureagi/examples/bundled.yaml \
  --set image.registry=<registry> --set image.tag=<tag> \
  --namespace futureagi --create-namespace --timeout 20m
```

For production, start from `examples/external.yaml` (your own Postgres,
ClickHouse, Redis, Temporal and S3-compatible storage) or a cloud example
(`examples/cloud/`), add a size (`examples/sizes/`) and a way in
(`examples/gateway-api.yaml`, or an Ingress example); bundled datastores are
for evaluation only (one replica, no backups). The examples ship inside the
chart: `helm pull oci://ghcr.io/future-agi/charts/futureagi --version X.Y.Z --untar`.
For the Enterprise edition, add `--set edition=ee` and a license from a
Secret (`license.existingSecret`); see `examples/enterprise.yaml`.

Application settings: every key in the [configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)
marked **H** can be set through the chart. Most have a named value; any other
goes in `config.extraEnv` (secrets in `secrets.extra`, or your own Secrets and
ConfigMaps through `config.extraEnvFrom`). Telemetry is `config.telemetry`.
The [chart README](deploy/helm/futureagi/README.md) covers verification, the
external datastore contract, sizing, exposure, Enterprise, secrets, upgrades,
backups, GitOps, security and troubleshooting, and lists every value.

### Development (hot reload)

For contributors changing the code:

```bash
./bin/dev                        # Standalone with hot reload
./bin/dev --distributed          # the Distributed topology, only when a change needs it
```

The first run builds every image from your checkout and installs through
`./bin/install --from-source`. After that, Python changes under `futureagi/`
restart the API, and the UI on <http://localhost:3000> is the Vite dev server
with hot module replacement. See [Local development](https://docs.futureagi.com/docs/self-hosting/development) for
what reloads, what needs `./bin/dev rebuild`, migrations, tests and
troubleshooting.

### Frontend only

For users who run the backend elsewhere (a VM, another Compose project, a
Kubernetes cluster) and only want a local UI container:

```bash
VITE_HOST_API=https://api.your-backend.example.com \
  docker compose -f docker-compose.frontend.yml up -d
```

Or set `VITE_HOST_API` in `.env` and run without the inline variable. Restart
the container to pick up a change; no rebuild is needed (the entrypoint
regenerates `/config.js` from `VITE_HOST_API` on each start).

### Installing a branch from source

The published images are built from `main`. A checkout of any other branch,
`dev` included, has code those images do not, so run it from source:

```bash
git checkout dev
./bin/install --from-source                   # Standalone
./bin/install --distributed --from-source     # Distributed
```

`--from-source` builds, in order: the backend (`futureagi/Dockerfile.oss`) as
`futureagi/future-agi:local` (the slim variant for Standalone, the default one
with `--distributed`; see [Backend variants](https://docs.futureagi.com/docs/self-hosting/images#backend-variants)),
then `futureagi/frontend:local`,
`futureagi/fi-collector:local` and `futureagi/agentcc-gateway:local`, and for
Standalone the app image `futureagi/standalone:local` from those four
(`deploy/standalone/Dockerfile`). It writes `FUTURE_AGI_VERSION=local` to `.env`
(Distributed also gets `FRONTEND_VERSION`, `AGENTCC_GATEWAY_VERSION` and
`FI_COLLECTOR_VERSION=local`) and never tries to pull those images.

- The builds are native, so this is also how you get arm64 images on Apple Silicon.
- The frontend build is memory-hungry: give Docker 8 GB while building. Expect
  the first build to take a while; later builds reuse Docker's cache.
- After `git pull`, run `./bin/install --from-source` again to rebuild.
- A later `./bin/install` without the flag keeps using the `local` images. To
  go back to published images, empty `FUTURE_AGI_VERSION` (and, in
  Distributed, the three tags above) in `.env` and re-run `./bin/install`.

### Switching between Standalone and Distributed

Moving an existing install from one setup to another, data included, is not
supported. That includes growing a Standalone install into Distributed or
Helm: the only way from Standalone to either is a fresh install, so if you
expect to outgrow one host, start on Distributed or Helm. Standalone keeps its
workflows and stored files in its `app-data` volume, and Distributed syncs
Postgres to ClickHouse through PeerDB instead of the outbox, so the data would
not carry over. `bin/install` therefore never switches an install that
has data:

- A re-run keeps whatever `.env` records (`COMPOSE_FILE`).
- An install made before Standalone existed is recognised by its volumes
  (MinIO, Redis, RabbitMQ, PeerDB, Kafka, collector) or containers
  (`backend`, `worker`, ...) and stays on Distributed; the installer records
  `COMPOSE_FILE` for it and says so. Deleting the `COMPOSE_FILE` line does not
  move it: the next run puts it back.
- `--distributed` stops with an error for a project that holds a Standalone
  install (its `app` container or `app-data` volume), before changing `.env`.
  `--force` does not override this.
- A `COMPOSE_FILE` set in your shell wins over `.env` in Docker Compose. It
  has to list the chosen setup's compose file and not the other one, or the
  installer stops before it records the setup or wipes volumes. Unset it
  (`unset COMPOSE_FILE`), or set it to the value the installer prints, and
  run the installer again.

To switch, back up what you need (see [Backups](#backups)), then start fresh:

```bash
# Standalone → Distributed
./bin/uninstall --wipe-data
./bin/install --distributed            # or, in one step: ./bin/install --distributed --wipe-volumes

# Distributed → Standalone
./bin/uninstall --wipe-data
# delete the COMPOSE_FILE= line from .env
./bin/install
```

`--wipe-data` keeps `.env`, so the new install reuses its secrets. To try the
other setup without touching this one, run it as a separate project instead:
a second checkout with another `COMPOSE_PROJECT_NAME` and other ports in its
`.env` (see [Host ports](https://docs.futureagi.com/docs/self-hosting/configuration/reference#host-ports)).

For Helm, install the chart (see [Helm](#helm-distributed-on-kubernetes)),
then remove the Compose install with `./bin/uninstall --wipe-data`. The chart
does not read `.env`: carry what you need from it over in the chart's values.

---

## Optional feature extras

Standalone's `app` image is built on the **slim** backend: heavy ML, audio
and voice dependencies and several SDKs are not installed, which keeps that
backend around 340 MB to download. Distributed and Helm run the default
backend, which also has the `sandbox`, `billing`, `ops`, `gcp`, `langchain`,
`rabbitmq`, `localizer` and `pii` extras, `uv`, git and the minimal LGPL
`ffmpeg`/`ffprobe` build
([Backend variants](https://docs.futureagi.com/docs/self-hosting/images#backend-variants)). Neither has `audio`,
`ml`, `voice`, `prompt-opt` or `vectordb`. Most features work out of
the box. The ones below need an optional dependency group ("extra") baked into
the image:

| Feature                                                                                                                                                                                                                           | Extra                         |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------- |
| Audio evals: TTS/STT via ElevenLabs, audio decoding (av, librosa)                                                                                                                                                                 | `audio`                       |
| ML-based evals: torch models, HuggingFace datasets/transformers                                                                                                                                                                   | `ml`                          |
| Voice simulation: LiveKit calls, Retell agents                                                                                                                                                                                    | `voice`                       |
| PII detection and scrubbing (Presidio, spaCy)                                                                                                                                                                                     | `pii`                         |
| Prompt optimization (Optuna, GEPA). Starting or rerunning a job requires an Enterprise license that lists `optimization`. Previous runs remain readable.                                                                          | `prompt-opt`                  |
| Vector-DB dataset columns (Pinecone, Qdrant, Weaviate)                                                                                                                                                                            | `vectordb`                    |
| Vertex AI partner models (Claude, Llama, Mistral, Jamba and Codestral on Vertex), Model Garden, Gemma and PaLM, and Vertex tracing. Gemini, Imagen and embeddings on Vertex work without it                                       | `gcp`                         |
| Hosted agent runs on Daytona, E2B or boxd sandboxes                                                                                                                                                                               | `sandbox`                     |
| RabbitMQ channel layer (`CHANNEL_LAYER_BACKEND=rabbitmq`)                                                                                                                                                                         | `rabbitmq`                    |
| Error localization with the Claude Agent SDK (`ERROR_LOCALIZER_BACKEND=claude_agent_sdk`, the default outside Standalone; needed to localize simulation call audio). Standalone runs the `legacy` localizer, which needs no extra | `localizer`                   |
| Stripe billing tooling, Celery Flower, LangChain (none are used by the open-source app)                                                                                                                                           | `billing`, `ops`, `langchain` |

**What happens without the extra:** most optional features fail with an
`ImportError` that names the missing extra and points here; some evaluation
and clustering paths degrade gracefully and log that the capability is
unavailable. Voice simulation is gated up front and returns a clear "not
available in this build" API error. Without `gcp` the model picker does not
offer the Vertex partner models. Without `sandbox`, hosted runs on Daytona,
E2B or boxd answer `501 sandbox_sdk_missing`. Standalone's slim backend has neither
`gcp` nor `sandbox`. Standalone's slim backend has no `pii` either.

**PII redaction and where it applies:** a project's PII redaction runs on the
spans the backend ingests itself, through its gRPC trace service. For a
project with redaction enabled, that ingestion never stores a raw value. A
value that can never be scanned (too long, undecodable) is stored as
`[REDACTED: could not be scanned]`. When the engines fail, the batch is
rejected and retried after 1, 5 and 15 minutes, then dropped with a
`pii_scrub_batch_dropped` warning. Without the `pii` extra the engines always
fail, so every batch of that project is dropped. Spans sent to `fi-collector`, the default
OTLP ingestion path, are not redacted: the collector does not apply a
project's PII setting.

**To enable extras**, rebuild the backend image with the `EXTRAS` build
argument (comma-separated). `EXTRAS` replaces the variant's own list of
groups, so name every group you want:

```bash
# Distributed and Helm: the default backend's groups plus yours
docker build -f futureagi/Dockerfile.oss \
  --build-arg EXTRAS=sandbox,billing,ops,gcp,langchain,rabbitmq,localizer,pii,audio \
  -t future-agi-backend:with-extras ./futureagi

# Standalone: the slim backend with just the groups you add
docker build -f futureagi/Dockerfile.oss \
  --build-arg IMAGE_VARIANT=slim --build-arg EXTRAS=audio,pii \
  -t future-agi-backend:with-extras ./futureagi
```

In Distributed, point your compose file at the new tag (or add a `build:`
override for the `backend` and `worker` services). Standalone's app image is
built on top of the backend image, so rebuild it from the new tag. Name the
other three images too, at the release you checked out (`vX.Y.Z`); their
default, `latest`, stays on v1.68:

```bash
docker build -f deploy/standalone/Dockerfile \
  --build-arg BACKEND_IMAGE=future-agi-backend:with-extras \
  --build-arg FRONTEND_IMAGE=futureagi/frontend:vX.Y.Z \
  --build-arg FI_COLLECTOR_IMAGE=futureagi/fi-collector:vX.Y.Z \
  --build-arg AGENTCC_GATEWAY_IMAGE=futureagi/agentcc-gateway:vX.Y.Z \
  -t futureagi/standalone:local deploy/standalone
```

Then set `FUTURE_AGI_VERSION=local`. Extra versions install from `uv.lock`, so
a rebuilt image gets the exact dependency resolution CI tests, not a fresh
re-resolve.

Installing every extra brings back the old "fat" image: several GB, most of it
the `ml` extra's PyTorch, which on `linux/amd64` pulls CUDA wheels. Only do
that if you need everything.

**Other build arguments** of `futureagi/Dockerfile.oss`. `IMAGE_VARIANT`
(`standard`, the default, or `slim`) sets the default of each one below; a
value you pass wins. Every image's build arguments are in
[Build arguments](https://docs.futureagi.com/docs/self-hosting/images#build-arguments).

| Build argument       | Default: standard / slim | What it changes                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| -------------------- | ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `FFMPEG_FLAVOR`      | `minimal` / `minimal`    | `minimal`: a small LGPL `ffmpeg`/`ffprobe` build with the formats the app handles (WAV, MP3, Ogg/Opus, FLAC, AAC/M4A, AMR, WMA, WebM, MP4, H.264/HEVC/VP8/VP9, AV1, WavPack, ProRes, and more); an upload in another codec fails with "Decoder not found". `debian`: Debian's ffmpeg package (about 145 MB and some 190 packages more than `minimal`). `none`: no ffmpeg, so audio upload and conversion, video thumbnails and Deepgram speech-to-text fail |
| `WITH_GIT`           | `true` / `false`         | git (about 29 MB). Hosted agent runs from a GitHub source need it and otherwise answer `501 git_unavailable`                                                                                                                                                                                                                                                                                                                                                |
| `SLIM_SITE_PACKAGES` | `0` / `1`                | `1` drops package test suites, type stubs, debug symbols and the Google API discovery documents the app does not call (about 63 MB); keep `0` for code that calls other Google APIs through `googleapiclient`                                                                                                                                                                                                                                               |
| `NLTK_DATA_PROFILE`  | `full` / `minimal`       | `minimal`: the English NLTK data the app loads. `full`: every language and the legacy packages (about 100 MB more)                                                                                                                                                                                                                                                                                                                                          |
| `WITH_UV`            | `true` / `false`         | `uv` and `uvx` in the image, for images built on top of this one that install more packages                                                                                                                                                                                                                                                                                                                                                                 |

The model-serving image (`futureagi/model_serving/Dockerfile.oss`) takes
`TORCH_BACKEND`: `cpu` by default, `cu126` for the CUDA build that releases
publish as `futureagi/serving:<version>-gpu`.

### Omega gateway and Console (optional)

The Omega Console is served to Future AGI at `/omega/console/?embed=1` on the
UI's origin. Nothing serves that path by default: it answers 404 JSON. To
serve the Console with a self-hosted install, follow
[deploy/README.md: Omega gateway](deploy/README.md#omega-gateway---profile-omega-optional)
and its [Omega Console](deploy/README.md#omega-console) steps (local
`OMEGA_CONSOLE_STATIC_DIR`, or the opt-in Compose `--profile omega-console-bundle`
/ Helm `omega.gateway.console.bundleImage.repository` once `omega-console-static`
is published by Omega EE's `publish-ee-registry` workflow to
`us-central1-docker.pkg.dev/futureagiprimary/omega-ee/omega-console-static:<version>`
and pinned by `@sha256:...` digest, and the check that `/omega/console/?embed=1`
answers 200).

#### Let the Console use the models of Future AGI

A Console chat can answer with a model from Future AGI's model list. Omega EE
signs each of these calls with a private key of its own, and Future AGI accepts
them only after you registered the public half. Until then such a chat answers
`host_model_unavailable`.

1. On the Omega EE machine, make the key pair. The private key stays there, as
   a `0600` file in a `0700` folder, owned by the user Omega EE runs as:

   ```bash
   install -d -m 700 ~/omega-run-key
   (umask 077 && openssl genpkey -algorithm ed25519 -out ~/omega-run-key/key.pem)
   openssl pkey -in ~/omega-run-key/key.pem -pubout -out ~/omega-run-key/key.pub.pem
   ```

   (macOS ships LibreSSL, which may not know `ed25519`: use OpenSSL 1.1.1 or newer.)

2. Copy `key.pub.pem` (never `key.pem`) to the Future AGI machine and register
   it there, in the checkout. Choose a deployment id and a key id, each up to 64
   letters, digits, `.`, `_` or `-`. The service in this command is `app` on
   Standalone and `backend` on Distributed:

   ```bash
   docker compose exec --user 10001 -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator \
     -e NO_STARTUP_DB_MUTATIONS=false app python manage.py agentcc_console_run_signer_keys \
     --add --deployment selfhost-1 --kid run-key-1 --operator you@example.com \
     --public-key="$(cat key.pub.pem)"
   ```

   Keep one deployment id. When keys of two deployments are active, Future AGI
   does not know which Omega EE it works with, and these chats stop for everyone.

3. List the keys. This changes nothing and needs no extra settings:

   ```bash
   docker compose exec --user 10001 -T app python manage.py agentcc_console_run_signer_keys
   ```

4. Set all five settings on Omega EE and restart it. When the key path or the key
   id is set and another one is missing, it does not start and names the missing
   ones:

   | Setting on Omega EE | Set it to |
   | --- | --- |
   | `OMEGA_CONSOLE_RUN_SIGNER_KEY_PATH` | the path of `key.pem` as Omega EE sees it |
   | `OMEGA_CONSOLE_RUN_SIGNER_KID` | the key id, `run-key-1` above |
   | `OMEGA_EE_DEPLOYMENT_ID` | the deployment id, `selfhost-1` above |
   | `OMEGA_FA_API_ORIGIN` | the address of the Future AGI API, without a path |
   | `OMEGA_FA_GATEWAY_ORIGIN` | the address that leads to the LLM gateway's run route (below), without a path |

   Omega EE accepts `https://` addresses, and `http://` only for its own
   machine (`localhost`). So the API (port 8000) and the gateway's run route
   each need a name with [HTTPS](deploy/README.md#reverse-proxy--tls), as in the
   split-domain layout there. An API under `/api` of another address does not fit.

   On Compose, the published port of the LLM gateway does not serve the run route,
   `/-/delegated/v1/chat/completions`. It is on the gateway's internal listener,
   which an HTTPS proxy reaches when it runs on the Compose network:

   - Distributed: `agentcc-gateway:8081`.
   - Standalone: `app:8081`, after you set `AGENTCC_ADMIN_LISTEN_ADDR=:8081` in
     `.env` and ran `docker compose up -d`.

   On Helm the gateway serves the route on the port of its own Service, with no
   setting.

   Pass on this one path and nothing else, and do not publish port 8081: the
   gateway's admin routes are there too.

Such a model answers as a Quick answer, without the agent's tools.

To change a key, register the new one first, under the same deployment id (two may
be active for a deployment) and a new key id, switch Omega EE over, then revoke
the old one. The id of a revoked key cannot be used again:

```bash
docker compose exec --user 10001 -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false app python manage.py agentcc_console_run_signer_keys \
  --revoke --kid run-key-1 --operator you@example.com
```

### Hosted agent runs on boxd

With `HOSTED_SANDBOX_PROVIDER=boxd`, each hosted run gets its own
[boxd](https://boxd.sh/?ref=future-agi) machine, restored from a snapshot you
make once. The machine is created isolated: it is not on your boxd org's
private network and holds no boxd credentials. The run's allowed domains and
CIDRs become the machine's egress allowlist in the same call that creates it,
and nothing else on the internet is reachable from it. The machine runs the
hosted ALK image as the `futureagi-alk` container, and every command and file
of the run goes through that container. A command's environment reaches it on
stdin, never in a command line or a file. The run deletes its machine when it
ends; a delete-after timer, renewed with the run's lease, deletes it if the
platform loses track of it. Before a sandbox is used, the platform checks that
its machine is isolated, has SSH off, has exactly the run's egress allowlist,
has every HTTPS route behind a boxd sign-in and exposes no raw port.

boxd sandboxes take no public callbacks. Each machine's HTTPS address
requires a boxd sign-in and its SSH is off, and the harness health check
reports `public_ingress: false`. A job whose voice agent takes provider
callbacks (agent mode `environment_backed` or `provider_import`) is refused
when it is submitted or preflighted, with `422 ingress_unsupported`, before
any sandbox starts. The hosted callback endpoint answers
`501 ingress_unsupported`, and RL sessions answer `501 rl_ingress_unsupported`.

To make the snapshot, create a new isolated machine (`--isolated`, or
`isolated=True` in the SDK) of the size every sandbox should have. An isolated
machine holds no logins or tokens of yours, so the snapshot carries none into
the sandboxes. 4 vCPU and 16 GiB match the default `ALK_BOXD_SNAPSHOT_*`
sizes. Run in it:

```bash
git clone https://github.com/future-agi/agent-learning-kit && cd agent-learning-kit
git checkout <the ALK revision you run>
docker build -f Dockerfile.hosted -t alk-hosted .
docker run -d --name futureagi-alk --init --privileged --network host \
  --restart unless-stopped alk-hosted
docker inspect --format '{{.Image}}' futureagi-alk   # ALK_BOXD_SNAPSHOT_DIGEST
```

The container is privileged so the harness can give each customer process its
own user and namespaces, as it does in an E2B sandbox; the machine is the
boundary. Then save the snapshot from your computer
(`boxd snapshots save <machine> alk-hosted`) and set `BOXD_API_KEY`,
`ALK_BOXD_SNAPSHOT`, `ALK_BOXD_SNAPSHOT_DIGEST` and, for another size,
`ALK_BOXD_SNAPSHOT_CPU_UNITS` and `ALK_BOXD_SNAPSHOT_MEMORY_MB`. Name the
version you saved (`alk-hosted@1`, from `boxd snapshots versions alk-hosted`),
so saving the snapshot again does not change running installs. Every key is
in the
[Configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference).

---

## Configuration

**Nothing is required for a local install.** `./bin/install` creates `.env`
from [`.env.example`](.env.example) and fills in the secrets; every other key
has a working default. Every variable, its default, which setup reads it and
what goes wrong when it is wrong is in the
**[Configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)**;
[Environment variables](https://docs.futureagi.com/docs/self-hosting/configuration/environment#what-to-set-by-situation) has a table of what to
set, by situation:

| You want to...                                       | Set                                                                                                                        |
| ---------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| Run LLM evals, the prompt playground, agent features | One provider key, e.g. `OPENAI_API_KEY` ([LLM providers](#configuring-llm-providers))                                      |
| Open the UI from another machine or a domain         | `VITE_HOST_API`, `BASE_URL`, `FRONTEND_URL`, `APP_URL`, `MINIO_URL` ([below](#opening-the-ui-from-another-machine))        |
| Send invites and password resets by email            | `MAILGUN_API_KEY`, `MAILGUN_SENDER_DOMAIN`, `DEFAULT_FROM_EMAIL`, optionally `DEFAULT_REPLY_TO_EMAIL` ([Email](#email))    |
| Stop sending deployment telemetry                    | `FUTURE_AGI_TELEMETRY_DISABLED=true`, or `./bin/install --no-telemetry` ([Telemetry](#telemetry-and-outbound-connections)) |
| Go to production                                     | The [production checklist](https://docs.futureagi.com/docs/self-hosting/production/checklist)                              |
| Use your own AG Grid Enterprise licence (optional)   | `VITE_AG_GRID_LICENSE_KEY`. Unset, the tables run on AG Grid Community: no trial watermark, no licence console messages    |

Docker Compose reads `.env` from the directory where you run it. Two lines
choose what runs: `COMPOSE_FILE` (unset: Standalone;
`docker-compose.distributed.yml`: Distributed) and `COMPOSE_PROFILES` (optional
services). `FUTURE_AGI_VERSION` is the tag of the Future AGI images: empty
means the release pinned in the checked-out compose file, a release such as
`v1.42.0` pins it, and `local` means images built by `--from-source`.
`./bin/install` and `./bin/update apply` refuse a `latest` or untagged image
unless `FI_ALLOW_FLOATING_IMAGES=1` is set. After changing `.env`, run `docker compose up -d`: it
recreates the containers whose settings changed and keeps the data.

The keys of Future AGI's own cloud service (`HUBSPOT_API_TOKEN`,
`SLACK_WEBHOOK_CHANNEL`, `POSTHOG_API_KEY`, ...) stay empty
on a self-hosted install: empty means the feature is skipped and nothing is
sent. See [Telemetry and outbound connections](#telemetry-and-outbound-connections).

### Secrets that must be changed

On a fresh install `./bin/install` generates the secrets and writes them to
`.env`. Without it, the compose files fall back to defaults that are published
in this repository, and so are the same on every install (for `CH_PASSWORD`,
no password at all), while the API (port 8000) listens on all interfaces (and the UI on `3000` and
gateway on `8090` do too unless `FI_UI_BIND=127.0.0.1` / `FI_GATEWAY_BIND=127.0.0.1`):
set your own before anyone else can reach the
deployment. Which keys these are, their defaults, how to generate one, what
the installer does on an existing install and what breaks when you change one
later are in
[Generated by the installer](https://docs.futureagi.com/docs/self-hosting/configuration/reference#1-generated-by-the-installer).

By default, the gateway's admin endpoints (`/-/keys`, `/-/orgs`, `/-/config`,
`/-/metrics`, `/-/batches`, `/-/admin/...`) listen only on an internal port
(`127.0.0.1:8081` in Standalone, `:8081` on the Compose network in Distributed)
and are not reachable on the published gateway host port
(`AGENTCC_GATEWAY_PORT`, default `8090`). To opt in to serving admin endpoints
on the published gateway port, set `AGENTCC_ADMIN_LISTEN_ADDR=` (empty) and
`AGENTCC_ADMIN_URL=http://127.0.0.1:8080` (Standalone) or
`AGENTCC_ADMIN_URL=http://agentcc-gateway:8080` (Distributed) in `.env`, then
run `docker compose up -d`.

`CH_PASSWORD` is the password of ClickHouse's `default` user. ClickHouse
reads it at every start, as do the app, the collector and the bootstrap
jobs, so a new value would take effect at once, except where it was
stored: the dictionaries ClickHouse reads spans through, and on
Distributed the `ch_dest` peer, which PeerDB's init job creates with it
once. The installer therefore generates it on a fresh install only. On an
existing install it stops whenever `CH_PASSWORD` (in `.env`, or exported
in the shell) differs from the password ClickHouse runs with, which
`docker compose exec clickhouse printenv CLICKHOUSE_PASSWORD` prints: set
it back, or re-run with `--force` once you mean it. An install created
before the installer generated one keeps running without a password: the
installer leaves it empty and warns. To give such an install a password,
set `CH_PASSWORD` and run `docker compose up -d`: the bootstrap then
re-creates the dictionaries with it. On Distributed the Postgres →
ClickHouse sync stops until the `ch_dest` peer in PeerDB carries the new
password too, so leave it empty there unless you update that peer. A
password that is already set changes the same way, with the same caveat on
Distributed, but removing one is not supported: the bootstrap re-creates the
dictionaries only with a password, so they would keep the old one. No `<`,
`>` or `&` in it: ClickHouse reads it into its XML configuration.

#### Rotating the gateway admin token

**Before step 1:** If the gateway does not store batches in Redis, pause batch
submissions and finish outstanding work before recreating the gateway:
recreation ends the batches that still run. With a state folder
(`AGENTCC_STATE_DIR`, set on Standalone) finished batches and their idempotency
records stay. In memory both are discarded, even with an explicit owner, so
collect the results first; a retry can submit the work again. Keep submissions
paused until rotation is complete.

Apply each step to both the backend and the gateway. Recreate the affected
containers after each step's edits; a restart keeps the old environment.
Wait for every replica of both services to pick up the change before checking it
and moving on. Use the command for your deployment each time:

- **Root `.env` installs:** Set both tokens in the repository-root `.env` and
  run `docker compose up -d` with the install's existing Compose file selection.
- **Production overlay:** Set both `AGENTCC_ADMIN_TOKEN` and
  `AGENTCC_ADMIN_TOKEN_PREVIOUS` in `deploy/.env.production`, the `--env-file`
  that the production Compose helper reads. The helper passes both tokens to
  `backend` and `agentcc-gateway`. It reads only a file its owner alone can
  open (mode `600`, as `deploy/setup.sh` writes it): for one other users can
  open, run `chmod 600 deploy/.env.production`.
  At retirement, write `AGENTCC_ADMIN_TOKEN_PREVIOUS=` in that file;
  do not delete the entry. An overlap started with the previous token in the
  repository-root `.env` must move it into `deploy/.env.production` before
  upgrading: the helper's backend env file overrides the root `.env` and sets
  the previous token empty. Run the production command from the repository root
  at every step:

  ```bash
  python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
    -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
    up -d --no-build --wait --wait-timeout 1200
  ```

1. **Enable overlap.** Keep `AGENTCC_ADMIN_TOKEN` set to the old token and
   set `AGENTCC_ADMIN_TOKEN_PREVIOUS` to the new one. Verify that both tokens
   work before switching any caller.
2. **Switch callers.** Swap the values so the new token is current and the
   old one remains accepted. Move callers to the new token. Direct batch
   clients that omitted `X-Agentcc-Batch-Owner` must finish outstanding
   reads, cancellations and idempotent retries with the submitting token
   before retiring it. To carry a Redis-backed batch across gateway recreation
   and the token switch, send the same explicit owner on the initial submission
   and on every read, cancel and retry.
3. **Retire the old token.** Leave the new token current and explicitly set
   `AGENTCC_ADMIN_TOKEN_PREVIOUS=`. On every replica, check a protected route
   directly: `GET /-/config` on each gateway and `GET /agentcc/api-keys/bulk/`
   on each backend. Check only the status, not the response body. Retirement
   is complete when the current bearer returns 200 on both routes and the
   retired bearer returns 401 on the gateway and 403 on the backend.

### The Django admin

The Django admin (`/admin/` on the API) is where staff accounts open the
support tools, such as an SOS session that signs a staff member in as a user
to diagnose a problem. Both compose setups ship it off: `/admin/` answers 404.

To turn it on:

1. Make the account staff, and set up an authenticator app for it in the
   product (Settings > Security). The compose setups also set
   `ADMIN_REQUIRE_2FA=true`, so the admin asks for a code from that app after
   the password and refuses staff without one.
   `docker compose exec --user 10001 app python manage.py admin_staff_without_authenticator`
   (Distributed: `backend` instead of `app`) lists the staff accounts that
   have none.
2. Set `ADMIN_ENABLED=true` in `.env` and run `docker compose up -d`.

An SOS link from the admin works once, within 60 seconds, and only for the
staff member who created it: open it in a browser signed in to the admin as
you, or signed in to the product as your own staff account. The session it
starts has no refresh token and ends after an hour. Keep the admin off when
nobody needs it. See `ADMIN_ENABLED` and `ADMIN_REQUIRE_2FA` in the
[configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference).

### Ports reference

All ports are configurable in `.env`. `bin/install` checks the ones the chosen
setup publishes and offers a free port when one is taken. Which ports each
setup publishes, on which interfaces, and the variable that moves each one:
[Host ports](https://docs.futureagi.com/docs/self-hosting/configuration/reference#host-ports).

To run a second copy next to an existing install, use
`./bin/install --new-instance`, or a second checkout with another
`COMPOSE_PROJECT_NAME` and other ports in its `.env`.

#### Opening the UI from another machine

The API (`8000`) listens on all interfaces. The UI (`3000`) and LLM gateway
(`8090`) listen where `FI_UI_BIND` and `FI_GATEWAY_BIND` say, in Standalone,
Distributed and `docker-compose.frontend.yml`: every interface while they are
unset or empty, and `127.0.0.1` in the `.env` the installer writes for a new
install. Opening the UI from another machine needs four things:

1. **Expose the UI (or proxy it).** Where `.env` has `FI_UI_BIND=127.0.0.1`,
   change it to `FI_UI_BIND=0.0.0.0` and run
   `docker compose up -d` so port `3000` accepts connections from other hosts
   (or put a TLS reverse proxy on the host in front of `127.0.0.1:3000`). If
   remote callers also reach the LLM gateway directly on port `8090`, set
   `FI_GATEWAY_BIND=0.0.0.0` in `.env` as well and run `docker compose up -d`.
2. **The API's address.** The UI calls the API at `VITE_HOST_API`, which
   defaults to `http://localhost:8000` (the port follows `BACKEND_PORT`): on
   another device, `localhost` is that device. Set
   `VITE_HOST_API=http://<host>:8000` (or your API's https URL) in `.env` and
   run `docker compose up -d`. Once `FI_UI_BIND` exposes the UI, the installer
   prints the exact line for your LAN address. The API accepts requests from any
   web page by default. To accept only the UI's, set `CORS_RESTRICT_TO_UI=true`
   once `FRONTEND_URL` or `APP_URL` names its public address, or list the
   origins, the UI's among them, in `CORS_ALLOWED_ORIGINS`. `deploy/setup.sh`
   sets the switch in the file of a new production install.
3. **A route to object storage.** Object storage (9005) listens on `127.0.0.1`
   only, in both Compose setups (`./bin/dev --distributed` excepted), because
   its API accepts the root credentials. Every link to a stored file (dataset
   uploads and downloads, exports, audio and image previews) sends the browser
   to `MINIO_URL`, which defaults to `http://localhost:9005` and works only in
   a browser on the Docker host. Put a reverse proxy on the host in front of
   `127.0.0.1:9005`, for example a `files.example.com` virtual host with TLS
   that passes the path through unchanged (file URLs are
   `<MINIO_URL>/<bucket>/<key>`). For a single user, an SSH tunnel works too:
   `ssh -L 9005:127.0.0.1:9005 your-host`. Standalone refuses other containers
   on its networks with 403, so a proxy that runs in a container must not
   forward files to `app:9005`: give it `network_mode: host` and point it at
   `127.0.0.1:9005`.
4. **`MINIO_URL` set to the URL the browser uses**, such as
   `https://files.example.com` (or `http://localhost:9005` with the tunnel), in
   `.env`, followed by `docker compose up -d`.

The UI also reads some stored files itself (the PDF preview and its Download
file), so the object store answers browsers on one origin: the UI's, taken
from `FRONTEND_URL`, else `APP_URL`, else `http://localhost:<FRONTEND_PORT>`.
Open the UI at that address; a UI reached at another one (`127.0.0.1` in place
of `localhost`, say) cannot preview stored PDFs until one of them names it.

Setting `MINIO_URL` alone is not enough: the port it names must be reachable
from the browser. Publishing 9005 on all interfaces instead is possible with a
`docker-compose.override.yml`, but then anyone who can reach the port can try
the object-storage credentials, so set a strong `MINIO_ROOT_PASSWORD` first.
For a domain name, also set `BASE_URL`, `FRONTEND_URL` and `APP_URL`
([Public URLs](https://docs.futureagi.com/docs/self-hosting/configuration/reference#public-urls)). To send traces from SDKs on
other machines, put the proxy in front of the collector's `127.0.0.1:4318` the
same way and set `FI_COLLECTOR_PUBLIC_URL` to its URL: the in-app SDK snippet
and the setup screen then show it as `FI_TRACES_URL`, next to the API's URL
(`BASE_URL`, else `VITE_HOST_API`) as `FI_BASE_URL`.

The `/mcp` endpoint the UI shows, MCP OAuth discovery and the host the MCP
transport accepts all use one address: `MCP_SERVER_BASE_URL` when set on the
backend, else the backend's `MCP_SERVER_HOST` Django setting, else the API's
public URL (`BASE_URL`, else `VITE_HOST_API`, else
`http://localhost:<BACKEND_PORT>`; `BASE_URL` alone on Future AGI Cloud). If
MCP is served at a different address, set `MCP_SERVER_BASE_URL` to that base
URL, without `/mcp`. For MCP OAuth sign-in from another machine, that address
must use HTTPS. HTTP is supported for sign-in only on `localhost` or
`127.0.0.1`. The consent page stays on `FRONTEND_URL`.

#### The sign-in cookie

The UI keeps no refresh token in browser storage. The API sets it in an
HttpOnly cookie, `fi_refresh`, at sign-in, and clears it at logout. The API
sets and reads the cookie only for requests from a trusted UI origin:

- the API's own host name, on any port (the UI on 3000 and the API on 8000);
- `APP_URL` or `FRONTEND_URL`;
- `CORS_ALLOWED_ORIGINS`, `CORS_ALLOWED_ORIGIN_REGEXES` or
  `EXTRA_CSRF_ORIGINS`.

Allowing any origin for CORS does not make an origin trusted. A UI on an
origin that is not trusted cannot sign in: the browser reports a CORS error
for the sign-in request, and the API answers 403. SDK, CLI and API clients are
not affected: they keep the refresh token in the JSON body.

These variables on the backend change the cookie:

| Variable                     | Default                                  | When to set it                                                                                                                                           |
| ---------------------------- | ---------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `FI_REFRESH_COOKIE_SAMESITE` | `Lax`                                    | `None` when the UI and the API are on different sites (`app.example.com` and `api.example.net`). `None` makes the cookie Secure, so the API needs HTTPS. |
| `FI_REFRESH_COOKIE_DOMAIN`   | the API host only                        | A parent domain, to share the cookie between API hosts.                                                                                                  |
| `FI_REFRESH_COOKIE_PATH`     | `/accounts/` as the browser requested it | A proxy in front of the API adds or removes a path prefix, such as `/api/accounts/`.                                                                     |

The cookie is Secure when the UI or the API is served over HTTPS. A plain-HTTP
install gets a cookie without Secure. Serve both over HTTPS, and send
`Strict-Transport-Security` (HSTS) from the TLS proxy in front; the images do
not send it. The UI also sends a `Content-Security-Policy-Report-Only` header;
violations show in the browser console.

---

## Telemetry and outbound connections

A self-hosted install can send **deployment telemetry** to Future AGI. It is
off by default: an install sends nothing, not even a registration, until you
opt in with `FUTURE_AGI_ANALYTICS=true` and `FUTURE_AGI_TELEMETRY_DISABLED=false`
in `.env` (Helm: `config.telemetry=true`). Once on, it registers once with the
instance id, version and deployment type, and then sends usage counts on a
schedule and content-free journey events, such as sign-ins, API key creation
and one per request made with a sign-in, an API key, or an agent or MCP client header
(including the route template, method, status, duration, auth method, a
pseudonymous actor id, and organization and workspace ids). Recording an
event starts a best-effort send; events not yet sent are retried every 60
seconds by default. The registration carries the email addresses and email
domains of the install's owner, admin and staff accounts only with a separate
opt-in, `FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true` (Helm:
`config.telemetryShareAdminEmails=true`). It never sends traces, prompts,
completions, datasets or any other content. To opt out, install with
`./bin/install --no-telemetry` (Windows: `-NoTelemetry`), or set `FUTURE_AGI_TELEMETRY_DISABLED=true` in
`.env` and run `docker compose up -d` (Helm: `config.telemetry=false`).
Containers that read the setting send nothing, no registration included;
running containers keep their settings until they are recreated with the same
files and environment, and a value set in your shell or a compose override can
still turn it back on, which the installer reports. The telemetry opt-outs do
not cover licensing: using a managed model (Turing, Falcon AI or Protect)
sends the instance id and version, plus a hash of the license key when one is
set, for license activation, and an install with an Enterprise license key
sends a daily license heartbeat with its instance id, license id, version,
deployment type and usage counts unless
`FUTURE_AGI_ENTERPRISE_HEARTBEAT_DISABLED=true`. The installer shows what
telemetry sends before it asks for the first account's email.

Every other outside service (HubSpot, Slack, Mixpanel, PostHog, reCAPTCHA,
Sentry, Mailgun) stays off until you give it a key. Users' browsers load the
UI's fonts, icons and a few other assets from public hosts.

[Telemetry and outbound connections](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry) is the reference: the exact payloads
and schedule (nothing is sent when telemetry is off), how the opt-out works,
how to see what your install sent, and every other outbound connection, with
what an install that allows no outbound traffic must also set.

---

## Services and what they do

Image by image (ports, users, health checks, sizes): [Container images](https://docs.futureagi.com/docs/self-hosting/images).

### Standalone

| Service         | Purpose                                                                                                                                                                                                                                                                                                                             |
| --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `app`           | Everything except code execution and the databases, under one process supervisor: the Django API with its Temporal worker, the Temporal dev server (SQLite in the `app-data` volume), Redis (in memory), object storage (in `app-data`), the fi-collector trace collector, the agentcc-gateway LLM proxy, and nginx serving the UI. |
| `code-executor` | Non-privileged nsjail sandbox for Python and JavaScript code evals (`privileged: false`, `NET_ADMIN` init, seccomp + AppArmor confinement, isolated on the `executor` network).                                                                                                                                                     |
| `postgres`      | Primary transactional store (users, traces, datasets, evals, prompts, annotations).                                                                                                                                                                                                                                                 |
| `clickhouse`    | Analytics store for traces, spans, dashboards and evaluation queries. Fed from Postgres by an in-process outbox.                                                                                                                                                                                                                    |
| `serving`       | `ml` profile only. Embeddings and small-model inference.                                                                                                                                                                                                                                                                            |

### Distributed

| Service                                                  | Purpose                                                                                                                                                                                                                                                                                                                                                                                    |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `frontend`                                               | The React app served by nginx.                                                                                                                                                                                                                                                                                                                                                             |
| `backend`                                                | Django API: REST, gRPC and WebSockets. Reads and writes Postgres, ClickHouse, Redis and MinIO.                                                                                                                                                                                                                                                                                             |
| `worker`                                                 | Temporal worker polling every queue except the exact-aggregation queue and those in `TEMPORAL_EXCLUDED_QUEUES` (default: the simulation runner's). With the `all` or `workers` profile, per-queue workers (`worker-default`, `worker-tasks-s`, `-l`, `-xl`, `worker-trace-ingestion`, `worker-agent-compass`, `worker-simulation-runner`) join it.                                         |
| `worker-exact-aggregation`                               | Single-slot worker for exact analytics, the admission boundary for expensive queries.                                                                                                                                                                                                                                                                                                      |
| `agentcc-gateway`                                        | Go LLM proxy. Routes calls to OpenAI, Anthropic, Gemini, Bedrock, Vertex and others; retries, rate limits, logging.                                                                                                                                                                                                                                                                        |
| `serving`                                                | Embeddings and small-model inference.                                                                                                                                                                                                                                                                                                                                                      |
| `code-executor`                                          | Non-privileged nsjail sandbox for Python and JavaScript code evals (seccomp + AppArmor + `NET_ADMIN` init).                                                                                                                                                                                                                                                                                |
| `fi-collector`                                           | OTLP receiver: writes spans to ClickHouse.                                                                                                                                                                                                                                                                                                                                                 |
| `property-catalog-kafka`, `fi-property-catalog-consumer` | The observed-attribute catalog: the collector publishes span attributes to Kafka, the consumer indexes them for filter suggestions.                                                                                                                                                                                                                                                        |
| `postgres`                                               | Primary transactional store.                                                                                                                                                                                                                                                                                                                                                               |
| `clickhouse`                                             | Analytics store for traces, spans, dashboards and evaluation queries.                                                                                                                                                                                                                                                                                                                      |
| `redis`                                                  | Cache, rate limits, locks and live updates (the channel layer). Also the invalidation bus between the backend and fi-collector: the backend (`REDIS_URL`) and fi-collector (`FI_AUTH_REDIS_ADDR`) must point at the **same** Redis. A mismatch is a silent failure: key revocation and project-delete cache invalidation stop working, and the collector's auth cache only expires by TTL. **Required for gateway budgets that several replicas share:** while a configured Redis is unreachable, calls with a run budget get HTTP `503` (`budget_state_unavailable`), and so do calls held to a blocking budget with `budgets.admission_estimate` on; with that setting off, each replica goes on with its own count. `budgets.fail_mode: open` lets run-budget calls through. A gateway without Redis counts both in its own memory. `/readyz` reports `admission_cap_ledger: "absent"` without Redis and `"unavailable"` while it cannot be reached. Starting the gateway with `redis.require_durable: true` / `--require-durable-state-store` refuses boot if Redis is missing or lacks `maxmemory-policy noeviction` and AOF persistence. |
| `minio`                                                  | S3-compatible object storage (uploaded files, eval artifacts). The backend reaches it at `S3_ENDPOINT_URL` (a Docker host name); links returned to the browser use `MINIO_URL` (default `http://localhost:9005`). See [Opening the UI from another machine](#opening-the-ui-from-another-machine).                                                                                         |
| `temporal`                                               | Durable workflow server. Shares the main Postgres.                                                                                                                                                                                                                                                                                                                                         |
| `peerdb-*` (7 containers)                                | Postgres → ClickHouse change data capture.                                                                                                                                                                                                                                                                                                                                                 |

The one-shot jobs (`postgres-schema-bootstrap`, `clickhouse-native-bootstrap`,
`clickhouse-cdc-bootstrap`, `metrics-schema-bootstrap`, `peerdb-temporal-init`,
`peerdb-init`, `post-rollout-reconcile` and four for the catalog) set up the
schema, the mirrors and the catalog, then exit. `metrics-schema-bootstrap`
changes nothing unless `METRICS_ENABLED=1` is set in `.env`.

`post-rollout-reconcile` runs after the backend, the workers and fi-collector
have started. It encrypts at rest credentials that earlier releases stored in
plaintext or in a reversible encoding (API key secrets, monitor delivery URLs,
and Model Hub provider and BYOK keys). The UI starts
once it has finished, and on a fresh install or a restart it finds nothing to
do. If fi-collector is built from the checkout, start the stack with
`docker compose up -d --build` (as `./bin/install` does) so that it runs this
release too; if a fi-collector runs outside this Compose project, update it to
this release before `docker compose up`.

---

## Sandboxes on Omega EE (optional)

The Omega **Sandboxes** product runs on Omega EE, Future AGI's separate agent
platform (a separate deployment, not in this repository), which this install
reaches through the Omega gateway
([services/omega-gateway/README.md](services/omega-gateway/README.md)). To
start the `omega-gateway` sidecar with Compose (`--profile omega`, built from
`services/omega-gateway` with health checks when `OMEGA_GATEWAY_IMAGE` is unset)
— or add the gateway, the Console and an Omega EE server of this install's own
in one step ([Add Omega with the installer](deploy/README.md#add-omega-with-the-installer)) —
and toggle `VITE_OMEGA_CONSOLE` at runtime in `.env` (`/config.js`) without
rebuilding the frontend image, see
[deploy/README.md](deploy/README.md#omega-gateway---profile-omega-optional). An
organization can create a sandbox only when both of these are on:

1. **Future AGI admits the organization to `sandboxes`.** Self-hosted installs
   admit new organizations to the Omega products by default, after migrations
   and when the first owner is created; set `OMEGA_SELFHOST_DEFAULT_ADMIT=false`
   to opt out. On hosted Future AGI, `sandboxes` stays withheld from every
   organization until the release declares `hosted_sandboxes` in Future AGI's
   own `OMEGA_RELEASED_PARTS`. A rollout operator changes one organization with
   `omega_rollout` (`allow` or `deny`; run it in `app` for Standalone, `backend`
   for Distributed), and a superuser makes someone an operator first:

   ```bash
   docker compose exec --user 10001 app python manage.py omega_rollout grant-operator \
     --email <operator@example.com> --by <superuser@example.com> --reason "<why>"
   docker compose exec --user 10001 app python manage.py omega_rollout resolve-org \
     --email <owner@example.com>
   docker compose exec --user 10001 app python manage.py omega_rollout allow sandboxes \
     --org <org-uuid> --cohort staff --actor <operator@example.com> --reason "<why>"
   ```

   `resolve-org` prints the organization UUIDs the owner is an active member
   of, so `<org-uuid>` never comes from a display name (names are not unique)
   and no `manage.py shell` is needed, also under `ENV_TYPE=production` with
   `NO_STARTUP_DB_MUTATIONS=true`. The operator needs no `--staff` account:
   `grant-operator` gives only `operate_rollout`, while `--staff` would also
   open Django admin and support login.

   `allow` defaults to `--cohort partner`, which admits nothing until the
   product reaches stage `S1`; `--cohort staff` admits from `S0`.

2. **Omega EE has its sandbox runtime on.** Admitting `sandboxes` in Future AGI
   does not turn it on. EE decides by its own rule, and until it is on EE
   refuses every sandbox call with `sandboxes_unavailable`:
   - **One machine for Omega EE:** run Omega EE on a machine of its own, with
     the `selfhost` profile (`OMEGA_RELEASE_PROFILE=selfhost`) and local container
     sandbox env (`OMEGA_WORKSPACE_SANDBOXES=1`, `OMEGA_CONTAINER_SANDBOX=1`,
     `OMEGA_WORKSPACE_SANDBOX_ALLOW_LOCAL=1`), and
     [connect it to Future AGI](deploy/CONNECT-OMEGA.md). No
     `OMEGA_RELEASED_PARTS=hosted_sandboxes` declaration is needed there, unless
     sandboxes are to have [internet access](#internet-access-for-sandboxes). The
     Compose `--profile omega-ee` service next to Future AGI serves the Console
     and leaves these three settings at `0`: sandboxes need a Docker engine, and
     whoever controls that engine controls the machine it runs on.
   - **Two machines (a dedicated sandbox host):** declare
     `OMEGA_RELEASED_PARTS=hosted_sandboxes` on **both** the Console daemon and
     the sandbox-host daemon (the sandbox host runs under EE's hosted profile),
     then follow Omega EE `docs/sandboxes/SECOND-MACHINE.md` for the sandbox-host
     role, TLS, the CA (`OMEGA_WORKSPACE_SANDBOX_REMOTE_CA_FILE`), the remote
     host URL (`OMEGA_WORKSPACE_SANDBOX_REMOTE_HOST`) and the Console daemon's
     key (`OMEGA_WORKSPACE_SANDBOX_REMOTE_KEY_FILE`).

`futureagi/omega_rollout/readiness.py` states the same rule.

### Internet access for sandboxes

A sandbox has no network unless somebody asks for one. On an Omega EE that is
connected to Future AGI nobody can ask for one until you switch it on, also with
the `selfhost` profile: such a request is refused with `sandboxes_unavailable`
and the reason `hosted_network_off`.

With one machine for Omega EE:

1. On that machine, in the Omega EE checkout, install gVisor and build the image
   that sets the network rules of each sandbox:

   ```bash
   sudo sh deploy/selfhost/install-runtime.sh
   sh deploy/sandbox-egress/build.sh
   ```

   The first command reloads Docker; containers that run go on. When its last
   line names a value for `OMEGA_WORKSPACE_SANDBOX_DISK_QUOTA`, add that to Omega
   EE's settings.
2. Add these to Omega EE's settings too, and restart it. If
   `OMEGA_RELEASED_PARTS` is set already, add the two names to it, separated by
   commas:

   ```bash
   OMEGA_RELEASED_PARTS=hosted_sandboxes,sandbox_network_on
   OMEGA_WORKSPACE_SANDBOX_NETWORK_CEILING=allow-all-public
   OMEGA_WORKSPACE_SANDBOX_ALLOW_NETWORK=1
   ```

3. In Future AGI, an owner or admin of each workspace that may use it turns on
   **Settings > Sandboxes > Network > Allow sandboxes with outbound network** and
   saves. An API key cannot change this setting.
4. Turn on **Outbound network** for a new sandbox, or send `"network": "full"`
   when you make one through the API. Without it a sandbox still has no network.

What this means:

- A sandbox with a network can reach every public IPv4 address on every port as
  soon as it runs, and Omega EE sets no limit on its traffic. Whoever may make
  sandboxes in such a workspace can send data out, and other sites see your
  machine's address.
- To limit a sandbox to certain addresses, choose **Only listed addresses** in the
  form and list them, or send the list through the API:
  `"networkPolicy": {"mode": "allow-list", "allow": [{"cidr": "192.0.2.10/32"}]}`
  next to `"network": "full"`. It then reaches nothing else; a name works only
  when its own address and those of the sandbox's name servers are listed.
- Private addresses, the machine itself, the metadata address of cloud providers
  and all of IPv6 stay blocked.
- The computer an agent works on in a Console chat has no internet access, with
  or without these settings.

### Omega EE's address and token in Future AGI

For the **Future AGI Django API** (`futureagi/.env`, Compose `backend` service, or Helm `omega.gateway.ee.url` + `omega.internalToken.existingSecret`), set these variables (not in the gateway's env file):

| Variable                  | Set it to                                                                                                                                                                                                           |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `OMEGA_EE_INTERNAL_URL`   | Omega EE base URL reachable from the Django API so `POST /tracer/omega/deployments/<id>/observe/` verifies deployment existence and workspace ownership (Helm sets this automatically from `omega.gateway.ee.url`). |
| `OMEGA_EE_INTERNAL_TOKEN` | Shared internal service token configured on both the Django API and Omega EE so EE's observe-link ensure (`X-Omega-Service-Token` + `X-FI-Expected-Organization-Id`) authenticates cleanly.                         |

---

## Configuring LLM providers

Set a provider key in `.env` (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`GOOGLE_API_KEY` or the AWS pair) and run `docker compose up -d`; one provider
is enough to start. Workspaces can also add their own keys in the UI.

The LLM gateway ships with `agentcc-gateway/config.example.yaml`, which routes
OpenAI. To route more providers through it:

1. Copy the example:
   ```bash
   cp agentcc-gateway/config.example.yaml agentcc-gateway/config.yaml
   ```
2. Uncomment the providers you want (Anthropic, Gemini, Bedrock, Vertex, ...).
3. Set `AGENTCC_CONFIG_PATH=agentcc-gateway/config.yaml` in `.env`.
4. Set the matching `*_API_KEY` variables in `.env`.
5. Run `docker compose up -d`, which recreates `app` in Standalone and
   `agentcc-gateway` in Distributed. Later edits to `config.yaml` alone need a
   restart: `docker compose restart app` (Distributed: `agentcc-gateway`).

Your `config.yaml` is git-ignored. The example uses `${VAR}` interpolation so
the real key never has to live in the file, but treat it as a secret anyway.
The gateway runs as uid 65532 in Distributed, so a mounted config must be
readable by that user (mode `0644`).

### Gateway response cache

The gateway's response cache is **off by default** on a self-hosted install,
and the console cannot turn it on. Caching needs two switches: the
gateway-level `cache.enabled` key in the gateway config file, and the
organization's own cache opt-in.

1. If you have not already, copy the example config and point `.env` at it
   (steps 1 and 3 above):
   ```bash
   cp agentcc-gateway/config.example.yaml agentcc-gateway/config.yaml
   ```
   ```bash
   AGENTCC_CONFIG_PATH=agentcc-gateway/config.yaml
   ```
2. In `agentcc-gateway/config.yaml`, uncomment the `cache:` block and set
   `enabled: true`:
   ```yaml
   cache:
     enabled: true
     backend: memory # memory (default), disk, redis, s3, azure-blob, gcs
     default_ttl: 5m
     max_entries: 10000
     # semantic:            # optional, off by default: also match the same words
     #   enabled: true      # with other letter case, spaces or end punctuation
   ```
   The [gateway README](agentcc-gateway/README.md) describes every cache key and
   the per-request cache headers.
3. Apply it. If you just set `AGENTCC_CONFIG_PATH`, run `docker compose up -d`
   (a restart does not re-read `.env`). Otherwise run
   `docker compose restart app` (Distributed: `agentcc-gateway`).
4. Opt the organization in: **AI Gateway > Providers > Cache > Configure
   Cache** (or **AI Gateway > Settings > Org Config > Edit Config > Cache**), turn
   caching on and save. If you set `semantic` in step 2, also turn on **Match
   the same words written another way** there: it is off for every organization
   until you do.

The Cache tab then shows **Enabled: Yes**, and a second identical
non-streaming request returns the `X-Agentcc-Cache: hit_exact` header.

### Gateway video job state

Video generation is off by default. Before enabling it, configure the gateway's
Redis with AOF (`appendfsync everysec`) or RDB snapshots and
`maxmemory-policy noeviction` so job state survives restarts and memory pressure
does not evict it. The gateway logs a warning when it can read a policy other
than `noeviction`; managed Redis may deny that check. The default Standalone
in-memory Redis is insufficient for durable video state. See the
[video configuration](agentcc-gateway/docs/video-generation/configuration.md).

### Tool approvals on Standalone

With **Require approval** on a virtual server (**AI Gateway > Connectors & MCP**),
an agent's tool call waits until a person approves it. The gateway keeps these
requests in Redis, and the gateway of Standalone has none: it refuses every call
that needs approval with `policy_unavailable`, and the Approvals page says that
approvals need Redis.

Give the gateway a Redis of its own that saves to disk. Do not point it at the
Redis inside the `app` container: that one keeps nothing over a restart, and the
gateway would keep uploaded files there too.

1. Add the service to `docker-compose.override.yml`; if you have that file
   already, add these parts to it. If `.env` sets `COMPOSE_FILE`, as it does with
   Omega, [the file has to be named there](deploy/README.md#add-omega-with-the-installer).

   ```yaml
   services:
     gateway-redis:
       image: redis:7-alpine
       command: redis-server --appendonly yes --requirepass ${AGENTCC_REDIS_PASSWORD}
       volumes:
         - gateway-redis-data:/data
       restart: unless-stopped
   volumes:
     gateway-redis-data:
   ```

2. Add to `.env`:

   ```bash
   AGENTCC_REDIS_ADDRESS=gateway-redis:6379
   AGENTCC_REDIS_PASSWORD=<a long random value: openssl rand -hex 32>
   ```

3. Run `docker compose up -d`.

A request then waits on the Approvals page for five minutes. After the approval
the agent has to make the same call again, with the approval's id from the answer
to its first call. Requests and approvals outlast a restart.

The gateway then uses this Redis for more than approvals:

- **Uploaded files** from before are not copied. They answer 404 until you take
  the service and the two lines out again, so download what you still need first.
  New files expire after seven days. What else changes, for stored responses for
  example, is in
  [State without Redis](agentcc-gateway/README.md#state-without-redis).
- **When this Redis does not run**, the gateway refuses every call with 503
  `auth_store_unavailable`. It recovers by itself once Redis is back.
- **Backups:** add the volume `gateway-redis-data`.

### Vertex AI

Vertex needs a Bearer token from a GCP service account, not an API key. The
recommended pattern:

```yaml
vertex:
  base_url: "https://us-central1-aiplatform.googleapis.com"
  api_key: "${GOOGLE_ACCESS_TOKEN}"
  api_format: "gemini"
  headers:
    x-gcp-project: "${GCP_PROJECT_ID}"
    x-gcp-location: "us-central1"
```

Set `GOOGLE_ACCESS_TOKEN` in `.env` and rotate it through a sidecar that calls
`gcloud auth print-access-token`. Where the platform needs a service-account
JSON file, set `GOOGLE_APPLICATION_CREDENTIALS` to its absolute host path:
Compose mounts it read-only (see
[Google Cloud and Vertex AI](https://docs.futureagi.com/docs/self-hosting/configuration/reference#google-cloud-and-vertex-ai)).
Never commit the file or bake it into an image.

Vertex AI credentials (`GOOGLE_APPLICATION_CREDENTIALS` or `GOOGLE_ACCESS_TOKEN`
together with `GCP_PROJECT_ID` and `GCP_LOCATION`) are also required if you use
synthetic data generation. Without Vertex AI configured, synthetic dataset
generation requests will fail with a missing provider credentials error.

For an operator-configured Vertex provider on an official Google endpoint, you
can omit `api_key`. With no explicit provider credentials, the gateway uses the
service-account file named by `GOOGLE_APPLICATION_CREDENTIALS` if that variable
is set, or the GKE Workload Identity metadata server otherwise. An unreadable
or invalid ambient file does not prevent gateway startup, but the provider has
no bearer token; correct the file or unset the variable to use Workload Identity.

### Local models (Ollama, vLLM)

A model server on the Docker host, or a service in your Compose project, works
as a provider that a workspace adds in the UI (Gateway > Providers) with its
OpenAI-compatible base URL. Provider URLs on private networks are refused
until you allow them, for the gateway and the API alike:

```bash
echo "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS=true" >> .env
docker compose up -d
```

Anyone who can add a provider can then point the gateway and the API at any
address on those networks, the databases included (ClickHouse's `default` user
has no password while `CH_PASSWORD` is empty, as on installs made before the
installer generated one), so allow it only where all of them are trusted.
Loopback, link-local and cloud metadata addresses stay refused. A gateway or
API from before this setting ignores it and refuses every private URL. On
Helm, set `agentccGateway.allowPrivateProviderURLs=true`.

- **On the Docker host:** use `http://host.docker.internal:11434/v1` (Ollama)
  or `http://host.docker.internal:8000/v1` (vLLM), and make the server listen
  on an address containers reach (Ollama: `OLLAMA_HOST=0.0.0.0`). Docker
  Desktop, Colima and OrbStack resolve `host.docker.internal`; on Linux, add it
  in a `docker-compose.override.yml`, to `app` in Standalone (to
  `agentcc-gateway` and `backend` in Distributed):

  ```yaml
  services:
    app:
      extra_hosts:
        - "host.docker.internal:host-gateway"
  ```

- **As a Compose service:** add it to `docker-compose.override.yml` and use its
  service name, for example `http://ollama:11434/v1`.

---

## Provision the dedicated deployments engine (optional)

When Omega EE (a separate deployment, not in this repository) runs embedded in
Future AGI (host assertions enabled), it treats itself as a hosted control plane
and does not run project deployments on its own Docker engine. Until a dedicated
deployment engine is configured, Deployments calls answer
`503 deployments_unavailable`. For single-host evaluation, see the
[self-hosting installation guide](https://docs.futureagi.com/docs/self-hosting/installation#provision-the-dedicated-deployments-engine-optional),
which also covers the local-engine opt-in (`OMEGA_WORKSPACE_DEPLOY_ALLOW_LOCAL=1`),
loading the serve runtime image into the engine, and admitting Deployments for
the organization.

> **Preview security boundary:** Self-hosted Deployments is a preview. Run it
> only on a dedicated deploy-engine host you own, not shared with other
> workloads or tenants. Until a separate control daemon ships, the Omega EE
> server and its deploy engine are root-equivalent on that engine host. Each
> deployment's outbound network is isolated in its own network namespace by
> default.

### Steps to provision the dedicated engine

1. **Provision a dedicated Docker engine host** separate from the Future AGI
   control-plane host and expose its Docker daemon over mutual TLS (for
   example on TCP port `2376`) with dedicated CA, server, and client
   certificates.
2. **Reserve a host port range** on the dedicated engine host for deployed
   containers and allow inbound TLS traffic only from the Omega EE server.
3. **Configure Omega EE's environment** with:
   - `OMEGA_WORKSPACE_DEPLOY_ENGINE_ADDRESS`: hostname or IP address of the
     dedicated deployment engine host as reachable by Omega EE.
   - `OMEGA_WORKSPACE_DEPLOY_PORT_RANGE`: port range allocated on the
     dedicated engine host (matching the ports allowed through the engine
     host's firewall).
   - `DOCKER_HOST`: TLS endpoint of the dedicated engine daemon (for example
     `tcp://<engine-host>:2376`).
   - `DOCKER_TLS_VERIFY=1`: requires TLS verification against your CA.
   - `DOCKER_CERT_PATH`: directory mounted into Omega EE containing `ca.pem`,
     `cert.pem`, and `key.pem`.
4. **Mount the certificate directory and restart Omega EE** so it reloads the
   environment variables and connects to the dedicated engine over TLS.

### Permissions and troubleshooting

- Workspace **owners** and **admins** see a link to this guide under the
  `deployments_unavailable` state, and the exact steps once Omega EE includes
  `reason: dedicated_engine_required` in that answer. Other members are asked to
  contact a workspace owner or admin.
- Verify from the Omega EE container/host that `DOCKER_CERT_PATH` is readable
  and `DOCKER_HOST` is reachable over TLS if `deployments_unavailable` persists
  after restarting Omega EE.

---

## Email

Email is optional: you can create accounts from the command line
([Create your first account](#create-your-first-account)), invites return a
link to share, and an administrator resets passwords from the host
([Reset a password](#reset-a-password)). Without email, messages are written
to the app log instead of being sent.

To send invites and password resets by email, use
[Mailgun](https://www.mailgun.com/), the provider the app supports (it has a
free tier). Sign up, add a sending domain, copy your API key, and add to
`.env`:

```bash
MAILGUN_API_KEY=your-mailgun-api-key
MAILGUN_SENDER_DOMAIN=mail.yourdomain.com
DEFAULT_FROM_EMAIL=Future AGI <noreply@mail.yourdomain.com>
# Optional: where replies go. Unset, emails carry no Reply-To header.
DEFAULT_REPLY_TO_EMAIL=support@yourdomain.com
```

Then run `docker compose up -d`, which recreates `app` (Distributed: `backend`
and the workers). Every email the app sends comes from `DEFAULT_FROM_EMAIL`,
which must be on the sending domain; left empty, it is
`Future AGI <noreply@<MAILGUN_SENDER_DOMAIN>>`. "Forgot password" now emails
the reset link. Set `APP_URL` too: the links in emails are built from it
([Public URLs](https://docs.futureagi.com/docs/self-hosting/configuration/reference#public-urls)). SMTP settings are not read
from the environment. On Helm the same settings are `secrets.mailgunApiKey`,
`config.email.mailgunSenderDomain`, `config.email.fromEmail` and
`config.email.replyTo`.

---

## Upgrading

For installs **not enrolled in automatic updates**, the manual installer path is:

```bash
git pull
./bin/install            # add --from-source if you run a branch from source
```

If you are upgrading a **Standalone** install from an earlier release that
bundled MinIO (up to v1.68), `./bin/install` (and `.\bin\install.ps1`) checks
the `app-data` volume before restarting anything, stops while the previous
release keeps serving your files, and prints the exact
`deploy/standalone/migrate-object-store --to-image ...` command to run before
re-running the installer. See
[Standalone: moving uploads to the new object store](#upgrading) below.

Re-running the installer keeps your `.env` secrets, adds new keys from
`.env.example`, stays on the setup `.env` records, pulls the images `.env`
selects and waits for the stack to be ready. Migrations run automatically on
start. An install with empty version keys runs the release pinned in the
checked-out compose file, so it gets the new release this way; one whose version keys are
set, by you or by `./bin/update`, keeps running those versions until you change
the keys (or use `./bin/update`, below). If you upgrade with the installer, set
them all to the release you checked out, or empty them, before you run it:
older images are not made for newer Compose files.

Before `migrate` runs on Standalone, Distributed, or Helm (`bootstrap_install`), bootstrap checks `django_migrations` and refuses to proceed if Postgres records applied migrations missing from the running image (known renames such as `model_hub/0113 -> 0114` are allowlisted). If an intentional rollback hits this guard after verifying schema compatibility, set `FI_ALLOW_UNKNOWN_MIGRATIONS=true` on the Standalone `app` / Distributed `bootstrap` environment (or `config.extraEnv.FI_ALLOW_UNKNOWN_MIGRATIONS: "true"` on Helm) for that bootstrap run, otherwise redeploy the image that includes those migrations. On Standalone, the guard also runs on the cached-fingerprint skip path, so after a rollback keep `FI_ALLOW_UNKNOWN_MIGRATIONS=true` set across restarts until upgrading forward again.

When you upgrade from an earlier release, note these changes:

- **The `latest` image tags stay on v1.68.** The compose files of releases
  up to v1.68 follow `latest` when the version keys in `.env` are empty; such
  a checkout keeps running, and pulling, a matching v1.68 set. The compose
  files now name their release themselves. To upgrade, update the checkout
  (`git pull`, or `git checkout vX.Y.Z`) and run `./bin/install`. Do not only
  raise the version keys on a v1.68 checkout: Standalone would run without a
  code executor and Distributed's would not start, so every code evaluation
  would fail. If `.env` sets a version key to `latest` or `latest-gpu`, set it
  to this release (`vX.Y.Z`, `vX.Y.Z-gpu`) or empty it.
- **You can keep the UI and LLM gateway to the host.** Standalone, Distributed
  and `docker-compose.frontend.yml` publish them on `FI_UI_BIND` and
  `FI_GATEWAY_BIND`. An upgraded install keeps what it had, however you upgrade:
  unset or empty, both listen on every IPv4 and IPv6 interface, as in releases
  up to v1.68.0. When the UI or gateway container publishes its port on every
  interface and `.env` does not set the variable, `./bin/install` records that
  as `FI_UI_BIND=` and/or `FI_GATEWAY_BIND=` and says so (`0.0.0.0` or `::` when
  the port was published on IPv4 only or IPv6 only). A new install made with
  `./bin/install` or `deploy/setup.sh` gets `127.0.0.1` for both. One started
  with a bare `docker compose up -d` listens on every interface: set both lines
  below first.
  - **Security.** `0.0.0.0`, an empty value and an unset variable publish plain
    HTTP on every interface, and Docker's published ports bypass host firewalls
    such as `ufw`. When only a proxy on the host, or you on the host, open these
    ports, set `FI_UI_BIND=127.0.0.1` and `FI_GATEWAY_BIND=127.0.0.1` in `.env`
    (or `deploy/.env.production`) and run `docker compose up -d`. Otherwise
    restrict the ports to your proxy (cloud firewall, security group or the
    `DOCKER-USER` chain) and keep them off the internet.
  - **Production Compose (`deploy/.env.production`).** On an existing file
    `deploy/setup.sh` prints a notice naming each variable the file leaves
    unset, and writes neither. See
    [`deploy/README.md`](deploy/README.md#upgrading-a-production-install).
- **The Distributed UI image no longer runs as root.** `futureagi/frontend`
  runs as uid 101 and listens on 8080 and 8443, not on 80 and 443. The shipped
  Compose files are updated; an override of your own is not, and no tool checks
  it for you.
  - With your own certificate (`docker-compose.native-tls.yml`), run
    `sudo chown 101:101 certs/dashboard/tls.key` before the upgrade: the UI
    does not start while uid 101 cannot read the key. Your renewal job must
    leave each new key readable by uid 101 too. Together with the upgrade, not
    earlier, set `FRONTEND_HTTP_PORT` to `"8080"` and `FRONTEND_TLS_PORT` to
    `"8443"` in the override, and publish `443:8443` instead of `443:443`. See
    [Native HTTPS](deploy/README.md#native-https-for-the-gateway-and-dashboard-compose).
  - Any other override or proxy container that uses port 80 of the `frontend`
    service must use 8080.
  - A `config.js` mounted from the host (read-only root filesystem) must belong
    to uid 101 too, or the browser gets none of the `VITE_*` settings.
- **Code evals run only in `code-executor`.** `CODE_EXECUTOR_LOCAL_FALLBACK`
  has no effect any more: up to v1.68 it let Distributed run code evals inside
  the backend and workers when `code-executor` could not be reached. If `.env`
  turns it on, make sure `code-executor` runs before you upgrade. Without it,
  every code eval fails with `Code executor unavailable`, built-in ones such as
  Is JSON, Equals and Regex included, and so do Python-code dataset columns.
  On Helm, `codeExecutor.localFallback=true` with the sandbox off is refused;
  see the chart's
  [UPGRADING.md](deploy/helm/futureagi/UPGRADING.md#code-executor-confinement-codeexecutorenabledtrue).
- **Collector metrics need a token.** fi-collector's `/metrics`, and the
  counters in its `/healthz` (port 9464), now require
  `Authorization: Bearer <FI_COLLECTOR_ADMIN_TOKEN>`; without it `/metrics`
  answers 401, and a Prometheus scrape job stops collecting. `./bin/install`
  writes the token to `.env`; an install updated another way has none until you
  add it. Helm generates it in `<release>-secrets` during the upgrade; to
  choose it first, set `secrets.extra.FI_COLLECTOR_ADMIN_TOKEN`, or add the key
  to the Secret named by `secrets.existingSecret`. Your scrape job can send the
  header before the upgrade: earlier releases ignore it.
- **A page of an API list holds at most 50,000 rows.** Releases up to v1.68.0
  had no maximum on most lists and on the CSV export of project runs. A larger
  `limit` or `page_size` is cut to 50,000 without an error: read `count` and
  `next` of a list, or export the runs page by page. `API_MAX_PAGE_SIZE` sets
  another maximum.
- **CSV files mark text that may be a formula.** In the annotation queue,
  gateway log and simulation run exports, text that a spreadsheet would run as a
  formula starts with an apostrophe. Numbers, phone numbers, `@` names and `- `
  list items stay as they are; a spreadsheet may show a phone number such as
  `+1-415-555-0100` as a calculated number. A call with an API key gets every
  value unchanged. The file of a queue too large to export at once is prepared
  in the background and marked for every caller. The CSV of a dataset holds the
  values as they are; tick **Safe for spreadsheets** in the Download dialog to
  mark formulas.
- **Service provider error rate alerts measure providers with errors.** The
  metric is now the share of providers that had at least one error, as the
  alert pages describe it; v1.68 and earlier measured the share that had none.
  Static alerts saved before v1.68 are converted and fire as before. Alerts
  created on a v1.68 release keep their numbers and are now judged on the
  share with errors, so one tuned to the values that release charted can fire
  all the time or never: review their thresholds after the upgrade. The
  migration prints how many there are, deleted ones included, on a line that
  ends `already current, now read on the share with errors: <count>`, and no
  such line when there are none.
- **Hugging Face dataset imports use each organization's own key.**
  `HUGGINGFACE_API_TOKEN` no longer has any effect. If `.env` sets it, save a
  Hugging Face key under **Settings › AI Providers** in every organization
  that imports gated or private datasets, before you upgrade.
- An install with telemetry turned off sends nothing, no registration
  included. Earlier releases still sent one registration, without email
  addresses.
- Every installer run makes `.env` private: it is rewritten owner-only
  (`0600`), and a `.env` that is a symlink is replaced by a private file
  holding the same values.
- The installer stops when `.env` has a quoted value that is never closed, or
  text after a closing quote that is not another assignment (Docker Compose
  cannot read such a file either). The message names the line number, never a
  value; fix that line by hand and run the installer again.
- `--from-source` writes `FUTURE_AGI_VERSION=local` (and, for Distributed, the
  other image tags) to `.env` only after the images are built, so a failed or
  interrupted build keeps the tags `.env` had.
- **Distributed without a `SECRET_KEY`: everyone signs in again once.** Up to
  v1.68, a Distributed install that set no `SECRET_KEY` ran on a value built
  into the compose file. This release generates a random key of the install's
  own on the first start and keeps it on the `secrets-data` volume. An install
  that has a `SECRET_KEY` in `.env` (a fresh `./bin/install` writes one, and
  production Compose requires it) keeps its key, as do Standalone and Helm.
  - After the upgrade people sign in again, and assistants and editors that
    are connected over MCP connect again. Invitation and password-reset links
    sent before the upgrade no longer open: send them again. Unsubscribe links
    in earlier emails stop working too.
  - What is stored stays usable: passwords, authenticator apps, recovery
    codes, API keys, Context credentials and provider keys.
  - Back up the `secrets-data` volume together with the database. Without it
    the next start generates another key, people sign in again, and
    authenticator apps set up on this release stop working (a recovery code
    still signs in).
  - Going back to v1.68 signs everyone out again, and an authenticator app set
    up on this release does not work there.
- `CODE_EXECUTOR_LOCAL_FALLBACK` has no effect any more. Up to v1.68 it let
  Distributed run code evals inside the backend and workers when
  `code-executor` could not be reached. If `.env` turns it on, make sure
  `code-executor` runs before you upgrade: without it every code eval fails,
  built-in ones such as Is JSON, Equals and Regex included. On Helm,
  `codeExecutor.localFallback=true` with the sandbox off is refused before
  anything changes; see the chart's
  [UPGRADING.md](deploy/helm/futureagi/UPGRADING.md#code-executor-confinement-codeexecutorenabledtrue).
- `code-executor` runs a code eval only when the call carries its bearer
  token, `CODE_EXECUTOR_API_TOKEN`, which the backend and the workers send.
  Re-running the installer writes one to `.env`. An install updated another
  way (`./bin/update`, or a `deploy/setup.sh` production install) has none
  until you add it: until then every code eval fails with
  [`Code executor refused the request`](#code-evals-fail-with-code-executor-refused-the-request).
  Helm generates one in `<release>-secrets`; with
  `secrets.existingSecret`, add the key to that Secret.
- Python code evals on Standalone now run in `code-executor`, which gives them
  no network by default; up to v1.68 they shared the app container's. An
  upgraded install keeps a network for them: when the app container is still
  the earlier release's and `.env` does not set the variable,
  `./bin/install` and a manual `./bin/update apply` write
  `CODE_EXECUTOR_ALLOW_NETWORK=true` and say so (not with
  `COMPOSE_PROFILES=sandbox` or an executor of your own). Evals then reach
  public addresses on ports 80 and 443; set `CODE_EXECUTOR_EGRESS_PORTS` if
  yours use other ports. If you upgrade with `git pull` and
  `docker compose up -d` alone, or after `docker compose down`, set the
  variable in `.env` yourself. Set it to `false` to run evals without a
  network. See [Code evals and the sandbox](#code-evals-and-the-sandbox).
- Distributed: upgrade fi-collector together with the backend. Use
  `./bin/install`, or `docker compose up -d --build`: a plain
  `docker compose up -d` keeps a fi-collector built from an earlier checkout.
  If `.env` sets `FI_COLLECTOR_VERSION`, set it to this release first. An older
  fi-collector refuses every trace with 401 once this release has encrypted the
  API keys; ingestion works again as soon as this release's fi-collector runs.
- Standalone installs that never set `INTEGRATION_ENCRYPTION_KEY` keep the key
  the app stored on its data volume, `/data/.integration-encryption-key`.
  `./bin/install` leaves `.env` without one and says so. Do not generate a new
  key: to have it in `.env`, copy that file's content.
- Standalone file storage (port 9005) refuses other containers. If your
  reverse proxy runs in a container, see
  [Opening the UI from another machine](#opening-the-ui-from-another-machine).
- On Linux hosts with AppArmor, `code-executor` runs unprivileged under the
  `fa-code-executor` AppArmor profile. `./bin/install` loads it automatically,
  but existing Standalone installs that update via `./bin/update` do not run
  the installer's profile step, so Docker cannot start `code-executor` until
  the profile is loaded on the host. `./bin/update check` and `apply` refuse
  the update while the host has not loaded it, so the running release keeps
  serving code evals. Run `sudo bash bin/lib/sandbox-profile.sh --no-recreate`
  to load it (`--no-recreate` leaves the running code-executor to the update),
  or set `CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor-relaxed`
  (or `unconfined`) in `.env`, then check again; see
  [Code evals and the sandbox](#code-evals-and-the-sandbox).

On Helm: `helm upgrade futureagi oci://ghcr.io/future-agi/charts/futureagi --version X.Y.Z --namespace futureagi -f my-values.yaml --wait --timeout 20m`,
always with your values file (never `--reuse-values` across versions);
the bootstrap Job migrates before any Deployment is rolled. See the
[chart README](deploy/helm/futureagi/README.md#upgrading).

**Automatic updates (Standalone, opt-in).** A Standalone install can opt in once to
updates that run by themselves, migrations included, with a cold backup and an
automatic restore if the new version fails. An install that opted in should not
be upgraded with `git pull` and `./bin/install`: that stops its automatic updates.
If you need manual changes, first complete the
[safe handoff to manual operations](deploy/update/README.md#safe-handoff-to-manual-operations).
See [Automatic updates](#automatic-updates-opt-in) below.

**Signed updates with rollback.** `./bin/update` applies a signed release to
a Docker Compose install. It backs up first, verifies every image digest
against the release's Sigstore-signed manifest, waits for the stack the way
`./bin/install` does, and can roll the update back. It changes only the image
version keys in `.env`:

```bash
git fetch --tags && git checkout vX.Y.Z   # the release's compose files
./bin/install --no-up -y                  # only if the release adds settings
./bin/update check                        # what would happen; changes nothing
./bin/update apply
```

The first update pins the version keys of an install that left them empty;
keep upgrading it with `./bin/update`. See
[`deploy/update/README.md`](deploy/update/README.md) for the backup hook,
production installs (a two-step update around the release's initialization
jobs), rollback and exit codes. A rollback puts back the previous versions,
not the previous data: to go back to a release before v1.60, see
[Upgrading to this release](#upgrading-to-this-release).

**Standalone: moving uploads to the new object store (upgrading from a release
that bundled MinIO).** Standalone keeps uploaded files in VersityGW, under
`/data/objects` on the `app-data` volume. Earlier releases kept them in a
bundled MinIO, whose files are in MinIO's own format. A Standalone install that used the
bundled store runs `deploy/standalone/migrate-object-store` once before
uploads work on this release. Distributed installs and installs on external
S3 storage (`STORAGE_BACKEND=s3` or `gcs`) need nothing.

Until it runs, object storage stays off and the rest of the app keeps running:
uploads fail, and the app container's health check, which also probes object
storage on `:9005`, fails, so Docker reports the container unhealthy once the
check's start period ends. Neither `./bin/update` nor `./bin/install` (or
`.\bin\install.ps1`) runs the migration automatically, and both check for it
before restarting anything: while the `app-data` volume still holds MinIO's
files (or a migration that stopped part way), they stop, keep the release you
came from running with your files (`./bin/update apply` also puts the version
keys in `.env` back), and print the exact command below. Run the script, then
re-run `./bin/update apply` or `./bin/install` (`.\bin\install.ps1`). Only a
plain `docker compose up -d` does not check: it starts this release with object
storage off until you run the script. On a Linux host with AppArmor, run
`sudo bash bin/lib/sandbox-profile.sh --no-recreate` before that `up`: without
the profile Docker cannot start `code-executor`, Compose then does not start
the `app` container either, and nothing answers until the profile is loaded and
you run `docker compose up -d` again. An automatic update (enrolled with
`./bin/update setup --mode apply`) waits for every container to report
healthy, which the app container does not while object storage is off, so
the update fails its readiness check and the updater restores the backup it
took and starts the release you came from again ([When the new version
fails: automatic restore](deploy/update/README.md#when-the-new-version-fails-automatic-restore)).
With automatic updates on, run the script for this release and then
`./bin/update apply` by hand. The container's log shows

```text
object storage: /data/objects holds data written by the previous bundled object store (MinIO). Uploads stay unavailable, and the container's health check (it probes :9005) fails, until it is migrated: run deploy/standalone/migrate-object-store (INSTALLATION.md › Upgrading); ./bin/update does not run it. Nothing under /data/objects was changed.
```

The new release leaves MinIO's files exactly as they are, ownership and modes
included, until the script moves them.

Run it on the Docker host, from the install's directory, with the release's
compose files checked out. It needs Docker Compose v2, `python3` 3.9 or newer
(as `./bin/update` does) and free space on the volume of about the size of
your current objects (1.05 × what they take on disk, plus 16 KiB per file for
the new store's metadata, plus 1 GiB; it checks before it starts, before each
object and again before the swap).
`--to-image` is this release's `futureagi/standalone` image, pinned by digest
when you have it:

```bash
git fetch --tags && git checkout vX.Y.Z
./bin/install        # prepares .env, the sandbox profile and the images, then
                     # stops; the release you came from keeps running
deploy/standalone/migrate-object-store --to-image futureagi/standalone:vX.Y.Z
./bin/install        # starts this release
```

Keep that order: the script stops the app, so whatever is still missing then
adds to the time the app is away. If you update with `./bin/update`, clear
everything it asks for first, then move the files:

```bash
git fetch --tags && git checkout vX.Y.Z
./bin/install --no-up -y                             # adds this release's settings to .env
sudo bash bin/lib/sandbox-profile.sh --no-recreate   # Linux hosts with AppArmor
./bin/update check                                   # must say "update available"
deploy/standalone/migrate-object-store --to-image futureagi/standalone:vX.Y.Z
./bin/update apply
```

`./bin/update apply` also refuses without a backup command
(`FUTURE_AGI_UPDATE_BACKUP_COMMAND` in `update.conf`), which `check` does not
report: set it before you run the script. If `check` says that signed updates
are not available yet, use `./bin/install` instead.

The script stops the `app` container. After the migration the app stays stopped
until you start this release with the last command of the steps you follow
above; Postgres and ClickHouse keep running. It runs the MinIO that wrote your
files with the keys it was created with, and lists every object, then runs this release's VersityGW next to it,
copies every object with its content type and metadata, reads each copy back
to check its size and sha256, lists the old store again to check that nothing
changed, and records a fingerprint of MinIO's files. Only then, with both
stores stopped, does it check that MinIO's files still match that fingerprint
and that the volume still has room, rename `/data/objects` to
`/data/objects.minio-legacy` and put the copy in its place. Before the copy and
again right before the rename it checks that the app container and every
other container on the volume are stopped, and it refuses otherwise.

The old MinIO writes only its own records under `.minio.sys`, except that it
acts on any lifecycle rules you set on a bucket: it may delete objects they
expire. The script runs it with `MINIO_SCANNER_SPEED=slowest` (MinIO has no
setting that turns lifecycle rules off); an object it deletes during the copy
is found by the checks above, and the next run drops it from the copy.

The keys of the old MinIO are the ones the releases with that store gave it:
`MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` as Docker Compose resolves them
from the install's `.env` (or your shell's environment, which wins over
`.env`), with `futureagi` for either one that is unset. The script asks
`docker compose config` for exactly those two lines; it never reads keys from
the app container. If you started the old release with other keys (a Compose
override file, say), put them in `.env` as `MINIO_ROOT_USER` and
`MINIO_ROOT_PASSWORD` for the migration.

If a run stops before the rename (an error, a full disk, Ctrl-C), the script
starts the app container again if it had stopped it, so the release you came
from goes on serving. After a reboot, or after Ctrl-C while the app was still
stopping, look a minute later with `docker compose ps -a`: if `app` is stopped,
start it yourself with `docker compose start app`. Then run the same command again when you
are ready: it checks every object of the old store again, copies what is new or
changed, drops what was deleted, and continues. A full disk stops the copy with
a message, never with a swap: make room on the volume, then run the command
again. Run after the migration, the script reports that the migration is done
and changes nothing.

To give up and stay on the earlier release, `/data/objects` is as MinIO left
it, but two things are left to do. Check out the release you came from again
(`git checkout v1.68.0`, for example) and set the version keys in `.env` back
if you changed them: with this release's Compose files, the next
`docker compose up -d` starts this release with object storage off. Then
delete the `FI_COLLECTOR_ADMIN_TOKEN` line that `./bin/install` added to
`.env`: with it, v1.68's app container never becomes healthy once it is
recreated. A later run of the script starts by checking every object again.
If you do not plan to run it again, free the space of the unfinished copy while
the earlier release runs. The command does nothing once a move has finished:

```bash
docker compose exec -u 0 app sh -c 'test -e /data/objects.minio-legacy || rm -rf /data/objects-v2 /data/objects-v2-meta /data/objects-migration'
```

When it refuses (exit code 3), `/data/objects` is as MinIO left it and nothing
is swapped in. Depending on how far the run got, the message says what did
change: the app container was stopped (if it is not running again,
`docker compose start app` starts the release you came from), and once the copy
has started, `/data` belongs to the group of the new store's user (18061) with
mode 0710, which the release you came from sets back to 0700 when it starts.
The copy in `/data/objects-v2` and the records in `/data/objects-migration`
stay for the next run.

One run at a time: each run holds a lock file,
`/data/objects-migration/lock` on the volume, naming the run, the Docker host
and the script's process, and removes it when it exits. A second run is
refused while the first holds it. A run that was killed (`kill -9`, a reboot)
leaves its lock behind; the next run on the same host takes it over when that
process is gone and no container of the migration runs. Otherwise the script
names the holder and stops: once you have made sure that run is over, remove
the lock with `deploy/standalone/migrate-object-store --break-lock --image
futureagi/standalone:vX.Y.Z`.

If you upgraded first and see the message above, run the script now (it stops
the app), then start the stack again with `docker compose up -d`.

Before stopping the app container, the script checks the running store for
buckets with versioning, encrypted objects, and object names a directory tree
cannot hold (such as `a` and `a/b` in one bucket). Releases that create the
Omega Hub bucket (`omega-hub`) create it with versioning enabled: when a
versioned bucket holds no older object versions or delete markers, the
migration proceeds without `--latest-only`. When older versions or delete
markers exist, the script refuses before stopping the app, prints what
`--latest-only` would drop, and prints the exact `--latest-only` command to
run (older versions stay in `/data/objects.minio-legacy` until
`--remove-legacy`). If the migration stops or fails before the swap after
stopping a running app container, it restarts the app container automatically
so the previous release stays running with `/data/objects` unchanged. A
bucket's access policy is copied when the new store accepts it; when VersityGW
refuses an older MinIO bucket policy (such as one carrying
`aws:principaltype`), the migration verifies the old policy's public scope,
writes the application's equivalent VersityGW policy without widening access,
and checks that a sample public object is readable while a sample private
object stays denied (refusing if the old policy cannot be expressed safely).
Unfinished multipart uploads are not copied.

To go back to the release you came from:

1. While this release's compose files are still checked out, and once no
   simulation, experiment or agent playground run is going on, run the
   Standalone commands of [Roll back](deploy/update/README.md#roll-back) in
   `deploy/update/README.md` ("Before rolling back a release that sealed
   `OrgApiKey.secret_key` at rest"), in the order shown: the first two need the
   running app, then the block stops it. Without them the earlier release
   answers every trace with 401, cannot read saved secrets, leaves every voice
   simulation waiting, cannot show a list of evaluators that holds a decision
   tree and, as it knows no access levels, lets every API key do everything.
2. Put MinIO's files back:

   ```bash
   deploy/standalone/migrate-object-store --restore-legacy
   ```

3. Delete the `FI_COLLECTOR_ADMIN_TOKEN` line from `.env`, where
   `./bin/install` added it for this release. With it, v1.68's collector
   answers the container's own health check with 401, and the app container
   never becomes healthy although the app works.
4. Roll back as usual: `./bin/update rollback --yes` (it first prints the
   `git checkout` that brings the earlier compose files back), or check out
   the earlier release, set the version in `.env` back and run
   `docker compose up -d`.

After a swap that stopped part way (a reboot during the renames),
`--restore-legacy` undoes that swap's renames instead: MinIO's files go back
to `/data/objects` and the copy to `/data/objects-v2`, where a later run checks
it again. Files uploaded after the migration are kept in
`/data/objects.versity-post-migration`, not deleted, but the app no longer opens
them: they answer 404 on the earlier release, and still do after you upgrade
again. Download the ones you need before you go back. Do not start the earlier
release on the volume without `--restore-legacy`. Once this release has proven
itself, free the space MinIO's files take (this cannot be undone):

```bash
deploy/standalone/migrate-object-store --remove-legacy
```

> **Upgrading from a release where `docker-compose.yml` was the Distributed
> stack.** The root `docker-compose.yml` is now Standalone, and the old
> topology moved to `docker-compose.distributed.yml`. `./bin/install`
> recognises an existing Distributed install by its volumes or containers,
> keeps it on Distributed and records
> `COMPOSE_FILE=docker-compose.distributed.yml` in `.env`. A `COMPOSE_FILE`
> exported in your shell wins over `.env`: if it still lists
> `docker-compose.yml`, the installer stops and says how to fix it. If you upgrade
> with plain `docker compose` instead, add that line to `.env` **before** running
> `docker compose up -d`. Without it Compose reads the new default file under
> the same project name: it recreates your `postgres` and `clickhouse`
> containers with Standalone's small-host settings (fewer Postgres
> connections, smaller ClickHouse pools) while the old backend and workers
> keep running against them, and adds an `app` container that fails on the
> ports they hold. Your data stays in its volumes. To recover, add the line,
> remove the stray container with `docker compose -f docker-compose.yml rm -sf app`,
> and run `./bin/install` (or `docker compose up -d`), which restores
> Distributed's settings.

**Retired services (upgrading from v1.41).** Distributed no longer runs
RabbitMQ (Redis carries live updates) or the Kafka catalog sequencer
(`fi-property-catalog-sequencer`, with its `property-catalog-supervisor` and
`property-catalog-postgres-bootstrap` jobs). An upgraded install keeps their
containers until you remove them (`./bin/install` points out RabbitMQ's),
because `up` leaves containers of dropped services alone. Once the upgraded
stack is healthy:

```bash
docker compose up -d --remove-orphans      # removes the retired containers
```

Their volumes, `rabbitmq-data` and `property-catalog-sequencer-data`, are
unused from then on: nothing in the current Compose files mounts them, and
`docker compose down -v` does not remove them either. Keep them until the
upgrade has proven itself and you will not roll back to v1.41, then delete
them (the prefix is your Compose project name):

```bash
docker volume rm futureagi_rabbitmq-data futureagi_property-catalog-sequencer-data
```

**Password-reset links.** `.env.example` used to ship
`OSS_RETURN_PASSWORD_RESET_LINK=true`, which hands reset links to anyone who
asks. Unless you want that (see [Reset a password](#reset-a-password)), delete
the line from your `.env` and run `docker compose up -d`. `./bin/install`
warns while the line is there.

**Simulation environment versioning.** When `HARNESS_VERSIONING_ENABLED=true`,
`bin/install`, `bin/install.ps1`, manual `bin/update apply`, and Helm
install/upgrade automatically run `harness_versions_backfill --auto` after
readiness/bootstrap so existing environments receive their versions without a
manual pre-upgrade step (scheduled automatic apply does not invoke it). When
`HARNESS_VERSIONING_ENABLED` is off, `--auto` reports `off` and makes no
writes. A failed backfill warns and can be retried; if progress still shows
`not_started` or a previous attempt needs retrying, run the operator command
below (in Standalone, use `app` in place of `backend`):

```bash
docker compose exec backend python manage.py harness_versions_backfill --check
docker compose exec -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py harness_versions_backfill --auto
```

`--check` changes nothing and lists what the backfill would do; fix every
error it reports first. The backfill writes to the database, so it runs as a
one-off operator process: the three variables apply to that process only, and
the running services keep `NO_STARTUP_DB_MUTATIONS=true`.

On Helm: `kubectl -n futureagi exec deploy/futureagi-backend -c backend -- python manage.py harness_versions_backfill --check`, then `kubectl -n futureagi exec deploy/futureagi-backend -c backend -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false python manage.py harness_versions_backfill --auto`.

The backfill is safe to run again later, for example for environments that were
busy the first time, and respects an explicit versioning-off setting. See the
[configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)
for the two flags that follow it.

**Topics hour counts.** The Topics pages now add up counts kept per hour
instead of reading every session of a period. Nothing needs doing: after the
upgrade the workers count the hours you already have, newest first, on the
`roll-topic-hour-counts` schedule. Until an hour is counted, and again after
anything in it changes, the pages read it from its sessions, so their numbers
are the same throughout; only a project with a lot of history is as slow as
before for the first minutes. The upgrade itself holds writes to the two Topics
tables, one table after the other, for the moment it takes to add its triggers;
workers may go on running. While a long write keeps it from a table it lets go
after 2 seconds and tries again, for about 4 minutes; if it gives up, run it
again. After a rollback the triggers go on noting which hours change, a few
small rows per batch of sessions, and the hours are counted when you upgrade
again. To take the migration out as well, put the app back to the earlier
version first, and only then reverse `0175_topic_hour_counts` with this
release's image: while this release runs without the migration's tables, its
Topics pages fail. The schedule looks for those triggers on each pass, once a
minute. From the pass that finds one missing or switched off, no hour is
counted, the pages read every session as before, and the workers log
`topics_hours_unmarked` with the triggers' names; until that pass the pages may
still use the counts. To repair that, run the command below with
`--install-triggers` in place of `--check`: it puts the missing triggers back
while everything runs, counts the hours again, and prints the
`ALTER TABLE … ENABLE TRIGGER` line for any that was switched off. Do not
reverse the migration for it: the running app reads its tables.

Sessions written while a trigger is off leave no note of it. If it is on again
before the next pass, nothing in the log says so, and the pages keep the old
counts of those hours. After any time with one of these triggers off, however
short (`ALTER TABLE … DISABLE TRIGGER`, or a restore or load with
`session_replication_role = replica`), run the command below with `--check`
once they are on again.

To count everything at once, or to check the counts against the sessions (in
Standalone, use `app` in place of `backend`):

```bash
docker compose exec -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py backfill_topic_hour_counts --check
```

A day that differs is reported, read from its sessions from then on and counted
again, and the command exits with an error. On Helm:
`kubectl -n futureagi exec deploy/futureagi-backend -c backend -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false python manage.py backfill_topic_hour_counts --check`.

**Reading a project's sessions again for Topics.** Topics reads a session once.
Sessions read before an upgrade keep the reading they have, and turning Topics
off and on keeps the readings and the topics. To have a project read from the
start, turn Topics off for it, run the command below, and turn Topics on again
(in Standalone, use `app` in place of `backend`). It removes every reading and
every topic of that project for good, the topics people added or renamed and
what they said of a reading included; its Topics settings stay, and so do its sessions and traces. The new
topics are other topics even where a name is the same: a link, an alert or a
saved explanation about an old one no longer finds it. Reading the last 30 days
again uses AI credits as the first time did.

Turning Topics on reads at most 20,000 sessions of the last 30 days, the newest
week first, and nothing older. A project that took in more than that day by day
gets only those back, and a start whose AI credits run out does not read the
rest later. So the command counts the readings of the last 30 days first, and
checks that the credits left cover them, and 500 sessions at least: with more
than 20,000 readings, or too few credits to read them again, it says so and
erases nothing. Add `--accept-loss` to erase all the same.

```bash
docker compose exec -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py topics_erase --organization <organization-id> --project <project-id> --scope project
```

On Helm:
`kubectl -n futureagi exec deploy/futureagi-backend -c backend -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false python manage.py topics_erase --organization <organization-id> --project <project-id> --scope project`.

**Members who have not signed in since they joined.** Up to v1.67 the first
request of a member gave them a seat in the default workspace, as a workspace
admin. Now that happens only for an organization Admin or Owner, so a Member or
Viewer who joined before the upgrade and had made no request gets `403`
(`no_workspace_access`) after it. An organization Admin can add each of them to
a workspace under **Settings › Members**, or one command adds them all to their
organization's default workspace (in Standalone, use `app` in place of
`backend`):

```bash
docker compose exec -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py backfill_default_workspace_access
```

That only counts them. To add them, repeat it with
`--apply --backup-file /tmp/seats.json` at the end, then keep the list of what
was added:
`docker compose exec -T backend cat /tmp/seats.json > seats.json`. A Member gets
a member seat and a Viewer a viewer seat. Anyone who was ever removed from a
workspace of the organization is left out, and a second run adds nothing. It
adds every active Member and Viewer who is in no workspace now, also those who
joined after the upgrade or whom you left without one on purpose, so look at the
count first. `--rollback-file /tmp/seats.json --apply` takes the added seats
back. On Helm:
`kubectl -n futureagi exec deploy/futureagi-backend -c backend -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false python manage.py backfill_default_workspace_access`.

**Agent provider keys.** Simulation agents now store their Vapi, Retell or
Bland API key encrypted with `INTEGRATION_ENCRYPTION_KEY`. Keys saved before
this release stay readable as they are. Once every service runs the new
release, encrypt them:

```bash
# Distributed
docker compose exec -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py encrypt_agent_api_keys
# Standalone: with the key the app keeps on its data volume when .env sets none
docker compose exec --user 10001 -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false app bash -c 'export INTEGRATION_ENCRYPTION_KEY="${INTEGRATION_ENCRYPTION_KEY:-$(cat /data/.integration-encryption-key)}"; exec python manage.py encrypt_agent_api_keys'
```

Add `--dry-run` to only count the plaintext keys. The command is safe to run
again and does nothing when every key is already encrypted; it stops without
changing anything when it finds no lasting encryption key. On Helm:
`kubectl -n futureagi exec deploy/futureagi-backend -c backend -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false python manage.py encrypt_agent_api_keys`.
Keep `INTEGRATION_ENCRYPTION_KEY` unchanged: a key encrypted with a lost
value cannot be read back.

**Pinning versions.** In Standalone, `FUTURE_AGI_VERSION` tags the app image.
In Distributed each image is versioned on its own: `FUTURE_AGI_VERSION` for
the backend and workers, `FRONTEND_VERSION`, `AGENTCC_GATEWAY_VERSION`,
`FI_COLLECTOR_VERSION`, `SERVING_VERSION`, `CODE_EXECUTOR_VERSION`. For a
release that does not change the Compose layout, bump the variable(s) in `.env`,
then:

```bash
docker compose pull
docker compose up -d
```

Changing only the image version is **not** a supported upgrade to a release
that adds a new default service (such as `code-executor` in Standalone): an
older `docker-compose.yml` will not start the new service and its feature will
be unavailable. In Distributed the code executor of a release after v1.68 does
not start under the Compose files of v1.68, which run it as `privileged` and
follow `latest` while the version variables are empty. Update the checkout's
compose files (`git pull` / `git checkout vX.Y.Z`) and run `./bin/install` (or
`./bin/update` after checking out the release) instead.

Downtime is about the time the app (or backend) takes to restart. In
Standalone, the LLM gateway (port 8090) does not wait for the app's
migrations: within seconds of the container starting, it answers `503` with a
`Retry-After` header while it loads its connector catalog, and for keys made
in the app until the API is up. That holds for the first 5 minutes after the
gateway starts; after that, while the API is still not up, such a key gets
`401` instead. Clients that retry on `503` ride out a
restart; only while the container itself is stopped do connections fail. To
roll back, set the bumped variable(s) to the previous tag and re-run the same
two commands (once this release has run, a tag before v1.60 also needs a
restore from backup: see [Upgrading to this release](#upgrading-to-this-release)).
To pin an exact image digest, use a `docker-compose.override.yml`,
never `FUTURE_AGI_VERSION`; see [Verifying an image](https://docs.futureagi.com/docs/self-hosting/images#verifying-an-image).

### Upgrading to this release

- **Prompt generation and improvement REST endpoints.** The legacy REST routes
  `POST /model-hub/prompt-templates/generate-prompt/` and
  `POST /model-hub/prompt-templates/improve-prompt/` return `503`
  (`prompt_job_unavailable`) in this release; prompt generation and improvement
  run through the Prompt Workbench UI socket flow instead.
- **Self-hosted billing and Stripe startup guard.** Self-hosted deployments
  bill through enterprise license keys and contracts managed in Django admin,
  not Stripe. Starting a self-hosted deployment (without `CLOUD_DEPLOYMENT`)
  with `STRIPE_SECRET_KEY`, `WEBHOOK_SECRET_LIVE`, `WEBHOOK_SECRET_TEST`, or
  `STRIPE_API_BASE` set fails closed at startup with `ImproperlyConfigured`
  naming the variable(s) to unset. Remove any unused Stripe variables from
  self-hosted `.env` files before upgrading.
- **Redis requirement for gateway enforcement.** Redis is required for gateway
  budgets and per-run budgets that several replicas share, and for auth/revocation
  invalidation. Without Redis, a gateway enforces blocking budgets and run budgets
  from its own memory. After a restart, blocking budgets return HTTP `503`
  (`budget_state_unavailable`) until the recorded spend is read, unless an
  organization explicitly sets `budgets.fail_mode: open`. Then the budgets of an
  organization, its keys and its users count the recorded spend again (a user's
  only while the organization stores its request logs). Team and tag budgets and
  run budgets start again from zero. Several replicas without Redis would each
  count on their own, so the Helm chart refuses that setup. Daily admission caps
  are not released: no call turns them on, with or without Redis. In
  multi-replica deployments, configure durable Redis (`maxmemory-policy
  noeviction` + AOF) and pass `--require-durable-state-store` (or
  `redis.require_durable: true`).
- **Managed models opt-in (`AGENTCC_MANAGED_MODELS_ON_FOR_NEW_ORGS`).**
  Unset/off by default on every shipped config. When explicitly enabled on a
  deployment whose gateway serves a `managed: true` provider (routed via Vercel
  AI Gateway at 0% default markup), newly created organizations start with
  managed models enabled while existing organizations keep their current
  setting.
- **Omega Hub search.** The migration `omega_hub.0003_entry_search_vector`
  rewrites the table of Hub entries. Until it ends, every page and command that
  reads an entry waits: one to two and a half milliseconds per entry, so about a
  minute with 50,000 entries. Upgrade a large Hub in quiet hours.
  - A long query or a running `pg_dump` that holds this table for more than 20
    seconds stops the migration with `canceling statement due to lock timeout`.
    Nothing is changed then. Let the query or the dump end and start the upgrade
    again. `PG_MIGRATION_LOCK_TIMEOUT_MS` (default `20000`) sets the limit.
  - The migration drops the index that earlier releases (v1.68.1 and older)
    search with. On the migrated database they still find the right entries, but
    a search takes seconds instead of milliseconds in a Hub with several
    thousand entries. This concerns servers of the earlier release that go on
    answering while the upgrade runs, and every rollback that leaves the
    database as it is. To have the old index back, reverse the migration before
    you roll back: see
    [Omega Hub search after a rollback](deploy/update/README.md#omega-hub-search-after-a-rollback).

Changing only the image version (keeping an earlier `docker-compose.yml` and
bumping `FUTURE_AGI_VERSION` alone, or using a retained-layout automatic update)
is **not** a supported upgrade to this release: Standalone now runs
`code-executor` as a default service, and an older compose file leaves it
absent so Python code evaluations fail. Check out this release's compose files
and update manually (`git pull && ./bin/install`, or `git checkout vX.Y.Z`
before `./bin/update`).

This release adds three ClickHouse CDC upgrades (`cdc_006` to `cdc_008`, new
`model_hub_dataset`, `model_hub_score` and `simulate_agent_version` columns):

- **Who applies it.** Standalone, Distributed (Compose) and Helm (in the
  pre-upgrade bootstrap Job) apply them automatically when this release starts.
  The production Compose overlay only inspects: its `clickhouse-cdc-bootstrap`
  job reports `"derived_upgrade_required": true` and boot waits until you apply
  `clickhouse-cdc-bootstrap --phase cdc --apply --wait-for-mirrors --timeout 900`
  once. See "Upgrading an existing install: ClickHouse CDC upgrades" in
  [`deploy/README.md`](deploy/README.md#upgrading-an-existing-install-clickhouse-cdc-upgrades).
- **Your own ClickHouse.** With an external ClickHouse, the bootstrap
  connects as the application's ClickHouse user (`CH_USERNAME`). That user
  keeps the read and write access it already has on the database: the
  application uses it, and the bootstrap's other steps, such as change data
  capture, create, read and write their own tables with it. The native
  schema step also needs the privileges below. It reads the storage policy,
  the database's table and column metadata and `spans`, then creates any new
  tables and upgrades retained pre-028 `spans` tables.

  ```sql
  GRANT SELECT ON system.storage_policies TO <user>;
  GRANT SHOW COLUMNS ON <database>.* TO <user>;
  GRANT SELECT ON <database>.spans TO <user>;
  GRANT CREATE TABLE ON <database>.* TO <user>;
  GRANT ALTER ADD COLUMN ON <database>.spans TO <user>;
  -- Change data capture adds this release's new columns to three tables:
  GRANT ALTER ADD COLUMN ON <database>.model_hub_dataset TO <user>;
  GRANT ALTER ADD COLUMN ON <database>.model_hub_score TO <user>;
  GRANT ALTER ADD COLUMN ON <database>.simulate_agent_version TO <user>;
  -- With CH_PASSWORD set, the trace, end-user and session dictionaries
  -- read their source tables as this user:
  GRANT SELECT ON <database>.traces TO <user>;
  GRANT SELECT ON <database>.end_users TO <user>;
  GRANT SELECT ON <database>.trace_sessions TO <user>;
  ```

  `system.tables`, `system.columns` and `system.settings` need no grant:
  every ClickHouse user can read them, and `SHOW COLUMNS` (which includes
  `SHOW TABLES`) decides which of this database's tables and columns they
  list.

  With `CH_PASSWORD` set, each dictionary keeps the user and password it was
  created with. When `CH_USERNAME` or `CH_PASSWORD` differs from those (a
  new user, a changed password, or a password set for the first time), the
  bootstrap re-creates the dictionaries with `CREATE OR REPLACE DICTIONARY`.
  ClickHouse builds each one under a temporary name, swaps it in and drops
  the old one, so for that run the user also needs:

  ```sql
  GRANT CREATE DICTIONARY, DROP DICTIONARY, DROP TABLE, SELECT, INSERT ON <database>.* TO <user>;
  ```

  Keeping the same user and password through the upgrade avoids this. When
  the native schema step cannot read or change what it needs, the bootstrap
  stops with an error and the new release does not start.

### Automatic updates (opt-in)

A Standalone install can opt in, once, to updates that run by themselves. They
are **off** unless you choose them:

```bash
./bin/install --auto-update apply   # during an install; setup runs after the stack is ready
./bin/update setup --mode apply     # on an existing install: prints what it will do, then asks
```

An interactive `./bin/install` also asks once, after stack readiness and the
first-account step:
`Opt in once to supported automatic updates? [y/N]`. `-y` alone never opts in.
Answering `y` there is your consent: setup then prints the disclosure below and
goes ahead without asking again. To read the disclosure before you agree, answer
`N` and run `./bin/update setup --mode apply`.

> **`--auto-update` needs a release with a signed update manifest.** Setup
> verifies the release you are running against its signed
> `future-agi-update-manifest.json` on the GitHub release. On a release that
> does not publish one, setup stops with `Setup incomplete: release_incomplete`
> and a `Failing check:` line saying the manifest is missing, and
> `./bin/install --auto-update ...` finishes the install but exits `3`. Upgrade
> manually as [Upgrading](#upgrading) describes until you run a release that
> has one (`./bin/update check` says so when none does).

For an unattended opt-in,
`./bin/update setup --mode apply --yes` acknowledges the same text:

> Automatic updates stop Future AGI, take a cold backup, and start the new
> version, which may migrate the database. Future AGI is unavailable while this
> happens (usually several minutes, longer for large databases). If the new
> version doesn't pass its health checks, the updater restores that backup and
> the previous version automatically. Anything written to the new version before
> a failed update is rolled back is discarded, in-flight jobs and the Redis cache
> are reset, and calls already made to outside services (webhooks, model
> providers) can't be undone. Some failures still need manual recovery: the
> updater stops and says so instead of guessing.

After you opt in, an owned cron entry or systemd timer runs
`./bin/update run` every five minutes. Every six hours by default, it checks for
a newer signed release using the stable channel and minor-jump limit by default;
`bin/update setup` can choose a different channel or version policy. When a
release qualifies, during the configured maintenance window (02:00-06:00 UTC by
default) it stops Future AGI, takes a cold backup of the Postgres, ClickHouse and
app data volumes into a private directory, and starts the new version, which runs
its own migrations. It keeps the new version only if its health checks pass and
it stays stable. The app answers with 503 while B boots, but may serve during the
stability period before success is durably decided; if B is then rejected, its
writes are rolled back. A rollout failure after the sealed backup normally
restores the backup and previous version, then quarantines that exact release
until you review it and clear the latch with `./bin/update retry`. A recovery
failure is direction-specific: an unsealed attempt reconciles quiescence, a
success already durably decided is finalized on B, and an incomplete sealed
restore is retried from retained evidence. If the updater cannot prove which
state is safe, it stops for operator review rather than guessing. A remains
stopped until B boots or the verified previous version is restored.

**Automatic apply requires published, signed exact-transition proof.** The
release's signed manifest must carry proof that the upgrade from your exact
installed version, layout and platform was rehearsed together with a restore.
Merging the implementation or opting in does not qualify a release. Releases
without usable proof, or whose estimated backup, migration and restore would not
fit the remaining window or free disk space, stay notify-only for you to review
and apply by hand. See [release eligibility](deploy/update/README.md#release-eligibility).

Requirements: the shipped Standalone layout with published images, no optional
profile and no extra service, volume or mount (the optional host-status overlay
adds one),
Python 3.9 or newer, Docker Compose v2, `cosign` v3 or newer on the host, and a
running cron daemon for the installer's default scheduler. On an existing
installation, setup can instead use an already-usable systemd manager. `apply`
and `download` also need a Linux host with a local Docker daemon whose storage
the updater can measure: Docker Desktop and other VM-backed or remote contexts
are refused. The checkout, its `.env` and Compose files, their parent
directories and your home directory must be owned by you (or root) and must not
be group- or world-writable: a clone made with umask `0002` is, so run
`chmod -R go-w` on the checkout first, and `umask 022` before a later `git pull`,
which writes files with your umask again. Setup installs nothing and
changes no global Docker or host setting. When something is missing it prints
`Setup incomplete` with the reason, then, where it can, a `Failing check:` line
naming the prerequisite, and exits `3`; `./bin/install` still finishes and
exits `3`. Distributed, production, Helm and native Windows installs are not
supported. Choose `--window`, `--timezone`, `--check-interval`,
`--backup-destination`, `--docker-context` or `--scheduler systemd` at setup:
they cannot be changed afterwards. `--mode notify` and `--mode download` check (and
cache images) without ever stopping anything.

Once set up, leave the checkout as it is. Editing `.env`, a `git pull` that
changes the Compose or bootstrap files, or a manual `./bin/update apply` makes later automatic
checks refuse with `configuration_changed`, and there is no command yet that
records the installation again.

For diagnostics, set `ENROLLED_CONTEXT` to the exact context name in setup's
`Verified Docker target` line; do not switch the global Docker context. Controls
use private host state, while `run` already pins the enrolled context.

```bash
: "${ENROLLED_CONTEXT:?Set this to the verified context name printed by setup}"
DOCKER_CONTEXT="$ENROLLED_CONTEXT" ./bin/update status
./bin/update disable                   # stop new work; enable --yes turns it back on
./bin/update pause --indefinite        # resume clears the pause
./bin/update setup --deactivate --yes  # remove the scheduler for good; keeps backups
```

Disable and pause never interrupt a restore that has already started. Backups
and the evidence of failed attempts are never deleted automatically. The app's
**Settings > Updates** page needs the optional host-status mount, which an install
set up this way cannot use yet; use the context-targeted host status above.
A recorded disable or a clear status is not a recovery-completion check: follow
[the safe handoff](deploy/update/README.md#safe-handoff-to-manual-operations)
before manual changes, stops or uninstalling.
See [automatic updates](deploy/update/README.md#automatic-updates-standalone) for
every reason a release stays notify-only, the time and disk estimates, what to do
when status says `recovery_required`, the budgets and the full command reference.

## Backups

Named Docker volumes hold all state. The prefix is the Compose project name
(`futureagi` unless `COMPOSE_PROJECT_NAME` says otherwise):

```bash
docker volume ls | grep futureagi
# futureagi_postgres-data
# futureagi_clickhouse-data
# futureagi_app-data        (Standalone: object storage, Temporal, collector spool)
# futureagi_minio-data      (Distributed; also redis-data, peerdb-*, property-catalog-kafka-data, ...)
```

To back up Postgres:

```bash
docker compose exec postgres \
  pg_dump -U futureagi -d futureagi --format=custom \
  > backup-$(date +%F).dump
```

To restore:

```bash
docker compose exec -T postgres \
  pg_restore -U futureagi -d futureagi --clean --if-exists \
  < backup-2026-04-22.dump
```

For ClickHouse, prefer `BACKUP TABLE ... TO S3(...)` rather than file-level
copies. See ClickHouse's
[Backup and Restore docs](https://clickhouse.com/docs/en/operations/backup).

Distributed's MinIO can be mirrored to any S3 endpoint with `mc mirror`. In
Standalone the stored files live in the `app-data` volume; back that volume up
alongside Postgres. It also holds the key saved credentials are encrypted with
(`/data/.integration-encryption-key`) when `.env` sets no
`INTEGRATION_ENCRYPTION_KEY`: without it those credentials cannot be read.

---

## Troubleshooting

### `Cannot connect to the Docker daemon`

Docker isn't running. Start Docker Desktop or Colima (macOS, Windows) or
`sudo systemctl start docker` (Linux).

### `bin/install` says Docker has too little memory

The Docker VM is smaller than the setup needs: 3 GB minimum for Standalone
(4 GB recommended), 6 GB minimum for a new Distributed install (12 GB
recommended). The message carries the fix for your runtime, for example
`colima stop && colima start --cpu 2 --memory 4`, or Docker Desktop →
Settings → Resources. `--force` continues anyway, at the risk of containers
being killed for lack of memory. Above the minimum, and for an existing
Distributed install at any size, it only warns.

### The UI shows "Future AGI is starting" for a long time

Standalone's first boot sets up Postgres, ClickHouse and Temporal, which takes
a few minutes; the page shows the current phase and switches to the app by
itself. If it stays on one phase, or the phase keeps starting over,
`docker compose logs -f app` says why: a failed bootstrap step prints its
error, waits 30 seconds and tries again. The usual causes are too little
memory (see above) and a changed `PG_PASSWORD`
([below](#backend-logs-fatal-password-authentication-failed-for-user-futureagi)).

On a slow or busy host the migrations of a first boot can take over half an
hour while the log keeps printing `Applying ...` lines. Docker reports the `app`
container as starting for up to an hour (its healthcheck's `start_period`), and
`./bin/install` waits as long (`INSTALL_READY_MAX_SECONDS`, 3600 by default,
at most 7200). If the installer gives up first, the stack keeps starting:
raise that value in `.env` and run `./bin/install` again, or follow
`docker compose logs -f app`.

After it is up, Standalone keeps its Temporal server (SQLite, inside `app`)
busy with 32 schedules. Six of them fire every 10 seconds: dataset and
experiment evals, optimization runs, inline and span evals, and the Postgres
to ClickHouse sync. A host short of CPU makes those pickups, and the UI, slow;
give Docker at least the 2 CPUs the [prerequisites](#prerequisites) ask for.
The API and the Temporal worker also share one process. On 6 CPUs, three
people clicking through heavy views at once (the e2e suite with three
workers) pushed slow API calls to 10–17 s and made Temporal's SQLite log
persistence timeouts; one or two stayed responsive. For more concurrent users
or a steady eval load, use [Distributed](#distributed-at-scale).

### `bin/install` says the project already holds a standalone install

You passed `--distributed` (or `.env` records
`COMPOSE_FILE=docker-compose.distributed.yml`) for a Compose project that
already runs Standalone. Its data cannot move to Distributed; see
[Switching between Standalone and Distributed](#switching-between-standalone-and-distributed).
If you did not mean to switch, delete the `COMPOSE_FILE` line from `.env` and
run `./bin/install` again.

### `bin/install` says an existing distributed install was detected

The project has volumes or containers only Distributed creates, typically
from a release where `docker-compose.yml` was the Distributed stack. The
installer keeps it there and records `COMPOSE_FILE` in `.env`; nothing is
lost. If it also finds a Standalone `app` container, a plain
`docker compose up -d` started the new default file against the old install:
remove that container with the `docker compose ... rm -sf app` command the
installer prints, then run `./bin/install` again.

### `bin/install` says `COMPOSE_FILE` is set in your shell

Docker Compose reads `COMPOSE_FILE` from your shell before `.env`, so the value
there decides which setup every `docker compose` command runs. The installer
stopped because that value does not start the setup it chose for this
project: it has to list that setup's compose file (`docker-compose.yml` for
Standalone, `docker-compose.distributed.yml` for Distributed) and not the
other one, and an empty value lists none. Run `unset COMPOSE_FILE` (on
Windows, `Remove-Item Env:COMPOSE_FILE`), remove it from your shell profile,
and run the command the installer prints: it includes `--distributed` when
you passed that flag, since `.env` does not record it yet. To keep extra
compose files, set `COMPOSE_FILE` to the value the installer prints instead,
when it prints one.

### `docker compose pull` failed: Docker Hub has no `futureagi/standalone:…`

The release you are installing was published before Standalone's image
existed (or Docker Hub is unreachable). Build the images from your checkout
instead: `./bin/install --from-source`. It needs an 8 GB Docker VM while
building.

### `bin/install` says Docker cannot see the checkout

Docker runs in a VM that shares only some host paths, and the stack
bind-mounts config files from the checkout. Colima shares your home directory
only; Docker Desktop shares what is under Settings → Resources → File
sharing. Move the clone under `$HOME`, or share its path
(`colima start --mount /path/to/future-agi`).

### `ERROR: You don't have enough free space in /var/cache/apt/archives/`

Docker Desktop's virtual disk is full. Either:

- Settings → Resources → Disk image size: raise it to 100 GB or more.
- Clean up: `docker system prune -af && docker builder prune -af`.

### `ports are not available: exposing port ... address already in use`

Another process is using that port. Stop it, or move the port in `.env`:

```
FRONTEND_PORT=3100
BACKEND_PORT=8100
```

`./bin/install` offers a free port on its own and writes it there. The UI's
API URL follows `BACKEND_PORT`, `APP_URL` follows `FRONTEND_PORT` and
`FI_COLLECTOR_PUBLIC_URL` follows `FI_COLLECTOR_OTLP_HTTP_PORT`, unless `.env`
sets them. If it sets `VITE_HOST_API` to a `localhost` URL, change its port as
well (`VITE_HOST_API=http://localhost:8100`); the installer does that for you
when it moves the port.

### Backend logs `FATAL: password authentication failed for user "futureagi"`

You changed `PG_PASSWORD` after the volume was created. Postgres sets the
password on first boot only. Either:

- Revert `PG_PASSWORD` to the original, or
- Wipe and reinitialize: `docker compose down -v` (destroys all data).

### UI or LLM gateway refuses connections from another machine

The installer publishes `FRONTEND_PORT` (`3000`) and `AGENTCC_GATEWAY_PORT`
(`8090`) of a new install on `127.0.0.1` (`FI_UI_BIND` and `FI_GATEWAY_BIND` in
`.env`). Remote browsers and clients then get connection refused unless a local
reverse proxy forwards to `127.0.0.1` or you expose the port(s) in `.env` and
run `docker compose up -d`:

```bash
FI_UI_BIND=0.0.0.0
FI_GATEWAY_BIND=0.0.0.0   # only if external callers reach the gateway on :8090
```

Remote browsers also need `VITE_HOST_API` and `MINIO_URL`; see
[Opening the UI from another machine](#opening-the-ui-from-another-machine).

### Frontend loads but API calls fail with CORS errors

The UI calls the API at `VITE_HOST_API`, which is unset or wrong: typically
the UI is opened from another machine or a domain while `VITE_HOST_API` still
means `http://localhost:8000` (or your `BACKEND_PORT`). Set it in `.env` (or
your production env file) to the URL the browser reaches the API on, and
recreate the container that serves the UI (`app` in Standalone, `frontend` in
Distributed):

```bash
echo "VITE_HOST_API=https://api.example.com" >> .env
docker compose up -d
```

The UI's `/config.js` is regenerated on each container start, so no rebuild
is needed.

### Setup checks (pre-flight)

The first-run setup screen checks every service the app depends on, and each
failed check links to its entry below. It knows which setup it runs in and
shows that setup's fix: Docker Compose commands for Standalone and
Distributed, and on Helm `kubectl -n <namespace> get pods`,
`kubectl -n <namespace> logs deploy/<release>-<service>` and the values to
check (for an external datastore, its host and credentials). The entries below
give the Compose commands.

### Pre-flight says **Object storage service** failed

Object storage is not answering, so dataset uploads, exports and media will
fail. Tracing, prompts and evals keep working.

In Standalone it runs inside the `app` container:

```bash
docker compose restart app
docker compose logs --tail=100 app
```

In Distributed it is the `minio` container:

```bash
docker compose up -d minio
```

Then re-run pre-flight. Standalone needs no S3 credentials at all: compose
points `S3_ENDPOINT_URL` at the bundled object storage and derives
`S3_ACCESS_KEY` / `S3_SECRET_KEY` from `MINIO_ROOT_USER` /
`MINIO_ROOT_PASSWORD`. `MINIO_ROOT_USER` defaults to `futureagi`;
`MINIO_ROOT_PASSWORD` is generated for your install by `./bin/install`. To use
your own, set both in `.env` and run `docker compose up -d`, which recreates
every container that uses them with the new values. The three `S3_*`
variables live in the compose `environment` block, which takes precedence
over `.env`, so setting them there has no effect.

### Pre-flight says **SSL/TLS certificate** failed

The UI or the API is reached on a public host name or address without a valid
https certificate, so browser and SDK traffic travels unencrypted. A
**Production** launch blocks on this; **Test flight** does not run the check.

On a local install the check is skipped instead of failing: when no
configured URL names a public host and the browser reached the API on a local
one. The configured URLs are `FRONTEND_URL` and `VITE_HOST_API` (or `BASE_URL`
when `VITE_HOST_API` is empty; on Helm, `urls.app` and `urls.api`); local
means `localhost`, a private or CGNAT (Tailscale) address, a single-label host
name, or a `.local`, `.internal` or `.lan` name. While every configured URL
is local, as on a default Helm install, a browser that came in on a public
host name or address fails the check: set the public https URLs.

To fix it, serve the UI and the API over https through a reverse proxy with a
valid certificate (Caddy, nginx, a cloud load balancer), then set both URLs in
`.env` and run `docker compose up -d` (Helm: `urls.app` and `urls.api`, or the
ingress hosts with TLS):

```bash
VITE_HOST_API=https://api.example.com
FRONTEND_URL=https://app.example.com
```

Re-run pre-flight. See [`deploy/README.md`](deploy/README.md#reverse-proxy--tls)
for proxy examples.

### Pre-flight says **Core application database** failed

Postgres is not answering, so nothing in the app loads.

```bash
docker compose up -d postgres
```

If it starts and the backend still cannot reach it, check `PG_PASSWORD` in
`.env`. A password changed after the volume was created gives
[`FATAL: password authentication failed`](#backend-logs-fatal-password-authentication-failed-for-user-futureagi).

### Pre-flight says **Tracing data warehouse** failed

ClickHouse is not answering, so traces, spans and dashboards will not load.
The rest of the app keeps working.

```bash
docker compose up -d clickhouse
```

First boot applies the schema and can take a minute; `docker compose logs
clickhouse` shows it.

### Pre-flight says **Cache and session store** failed

Redis is not answering, so sessions, caching and rate limits will not work.
In Standalone, Redis runs inside the `app` container, so restart that:
`docker compose restart app`. In Distributed:

```bash
docker compose up -d redis
```

### Pre-flight says **Websocket connection** failed

The channel layer that carries live updates is not answering, so they will
not reach the browser. Pages still load; they just stop refreshing on their
own. Both Compose setups use Redis for it. In Standalone, restart the `app`
container (`docker compose restart app`) and check `docker compose logs app`.
In Distributed, bring Redis back:

```bash
docker compose up -d redis
```

If Redis is up, check `WEBSOCKET_ENDPOINT` in `.env`: it must reach the backend
from every container (see [Application behaviour](https://docs.futureagi.com/docs/self-hosting/configuration/reference#application-behaviour)).

### Pre-flight says **LLM request gateway** failed

The gateway is not answering, so every LLM call fails: evaluations, the
playground and agents. In Standalone it runs inside the `app` container
(`docker compose restart app`, then `docker compose logs app`). In
Distributed:

```bash
docker compose up -d agentcc-gateway
```

It also needs at least one provider key to be useful. See
[Configuring LLM providers](#configuring-llm-providers).

### Pre-flight says **Async task engine** failed

Temporal is not answering, so evaluations, optimizations and scheduled jobs
will not run. In Standalone the Temporal dev server runs inside the `app`
container: `docker compose restart app`, then
`docker compose logs --tail=100 app`. In Distributed:

```bash
docker compose up -d temporal
```

If it starts and then restarts in a loop, that is usually Postgres. See
[`temporal-server` keeps restarting](#temporal-server-keeps-restarting).

### Pre-flight says **Trace ingestion** failed

The trace collector is not answering, so spans sent by the SDK will not
arrive. Traces already in ClickHouse still show. In Standalone it runs inside
the `app` container (`docker compose restart app`). In Distributed:

```bash
docker compose up -d fi-collector
```

### Pre-flight says **Django backend** failed

The backend is not answering on its port, so nothing in the app works.

```bash
docker compose up -d app                   # Standalone
docker compose logs --tail=50 app
docker compose up -d backend               # Distributed
docker compose logs --tail=50 backend
```

The logs carry the real reason. The usual one is Postgres, above.

### Pre-flight says **React frontend** failed

The frontend is not serving. If you are reading this inside the app, the
check is pointing somewhere else rather than at a dead container: confirm
`FRONTEND_URL` in `.env` matches the URL you actually opened.

```bash
docker compose up -d app          # Standalone: the UI is served by the app container
docker compose up -d frontend     # Distributed
```

### Pre-flight says **Agent fixer** failed

`serving` is not answering, so embedding-based evals, ground truth and Vector
DB columns will not run (and, with an Enterprise Edition license, Error Feed
clustering). Tracing, prompts and datasets keep working.

In Standalone `serving` is optional and off, and the check then shows as
skipped: add `ml` to `COMPOSE_PROFILES` in `.env` and run
`docker compose up -d`. In Distributed:

```bash
docker compose up -d serving
docker compose logs serving
```

It is the heaviest optional service: it needs a few GB of memory once its
models load. Distributed with an empty `MODEL_SERVING_URL` also skips the
check.

### Pre-flight says **Code execution sandbox** failed

`code-executor` is not answering, so custom code evaluations will not run.
In Standalone and Distributed, check and start it:

```bash
docker compose up -d code-executor
docker compose logs code-executor
```

If it fails to start or cannot launch jails, verify the AppArmor profile is
loaded (`deploy/seccomp/README.md`) and that the host allows unprivileged user
namespaces and init-time `CAP_NET_ADMIN`.
See [`clone: Operation not permitted`](#code-executor-crashes-with-clone-operation-not-permitted).

On Helm the sandbox is off by default (`codeExecutor.enabled=false`), so this
check fails until you turn it on with `codeExecutor.enabled=true` (nodes must
allow unprivileged user namespaces and carry the node seccomp/AppArmor profiles,
or set `codeExecutor.confinement=relaxed`). Until then, launch with **Test
flight**, where it is only a warning; custom code evals are refused meanwhile.

### `code-executor` crashes with `clone: Operation not permitted`

The host kernel or container runtime blocked unprivileged user namespaces or
AppArmor `userns` creation (`kernel.apparmor_restrict_unprivileged_userns=1` on
Ubuntu 23.10+ without the loaded `fa-code-executor` AppArmor profile, or
`userns-remap`, or a platform that forbids user namespaces/init `CAP_NET_ADMIN`
such as Fargate or Cloud Run). On Linux Docker hosts, load the AppArmor
profile as shown in [`deploy/seccomp/README.md`](deploy/seccomp/README.md) (`-abi3` on
AppArmor 3.x; `./bin/install` handles this), or run on a VM/node that allows
unprivileged user namespaces.

### JavaScript code evals fail with `JavaScript evals need Node.js`

The `code-executor` image includes Node.js and runs both Python and JavaScript.
This error means `CODE_EXECUTOR_URL` points at an older or custom server image
without Node.js; update `code-executor` (or unset a stale custom
`CODE_EXECUTOR_URL` in `.env` so Compose uses `http://code-executor:8060`) and
run `docker compose up -d`. See
[Code evals and the sandbox](#code-evals-and-the-sandbox).

### Code evals fail with `Code executor unavailable`

Code evals run only on `code-executor` (`CODE_EXECUTOR_LOCAL_FALLBACK` has no
effect; eval code never runs inside API or worker processes). When `app`, the
backend, or the workers cannot reach it (container not running, wrong
`CODE_EXECUTOR_URL`, or a worker added in `docker-compose.override.yml` that is
not on the `executor` network), each code eval fails closed with this error.
Start it with `docker compose up -d code-executor` and check
`docker compose logs code-executor`.

### Code evals fail with `Code executor refused the request`

`code-executor` runs only calls that carry its bearer token,
`CODE_EXECUTOR_API_TOKEN`. The message says which side is wrong:

- `CODE_EXECUTOR_API_TOKEN is not set on the code executor`: `code-executor`
  has no token, so it runs nothing.
- `CODE_EXECUTOR_API_TOKEN is missing here or differs from the code
executor's`: the backend or the worker sent none, or another value.

Give all of them the same value and recreate them. With Docker Compose, run
`./bin/install` again (it writes one to `.env` when it is empty), or add
`CODE_EXECUTOR_API_TOKEN=<openssl rand -hex 32>` to `.env`
(`deploy/.env.production` for a production install) and run
`docker compose up -d`. On Helm the chart generates it; with
`secrets.existingSecret`, add the `CODE_EXECUTOR_API_TOKEN` key to that Secret
and restart the pods. `GET /readyz` on `code-executor` answers 503 while it has
no token.

### `temporal-server` keeps restarting

Distributed. The Postgres connection is the usual cause. Check
`docker compose logs postgres` for out-of-memory kills, and raise the Docker
VM's memory to 12 GB or more.

### Filters suggest no attributes or values for older traces

Trace filters, dashboard widgets and task filters suggest the span attributes
and values that were indexed as spans arrived (the observed-attribute index,
written by the collector). Spans stored while nothing indexed them are
missing from the suggestions, although filtering on them still works when you
type the name and value. That covers Standalone and Helm installs made before
the collector wrote the index itself, and the gaps the collector logs as
`observed_catalog_handoff_gap`, with the affected project and time range in
the `observed_catalog_repair_scope` events that follow.

Index a project's older spans with `fi-observed-catalog-backfill`, which is in
the `app` container (Standalone). Without `--apply` it only previews, writing
nothing. Preview one day first:

```bash
docker compose exec app sh -c 'FI_PG_DSN="$FI_PG_READ" \
  FI_OBSERVED_BACKFILL_CH_URL="$FI_CH_URL" FI_OBSERVED_BACKFILL_CH_DATABASE="$FI_CH_DATABASE" \
  FI_OBSERVED_BACKFILL_CH_USERNAME="$CH_USERNAME" FI_OBSERVED_BACKFILL_CH_PASSWORD="$CH_PASSWORD" \
  exec fi-observed-catalog-backfill "$@"' backfill \
  --project <project UUID> --since 2026-09-01T00:00:00Z --until 2026-09-02T00:00:00Z
```

Every hour of the range takes at least one page, more for busy hours, and a
run stops after `--max-pages` pages (100 by default). A preview keeps no
progress, so a longer one needs `--max-pages` of at least the number of hours
in its range (a 30-day month has 720), or a shorter range.

To index, run it over the whole range you need with `--apply` and a
checkpoint, which records its progress. This range has 6552 hours, so
`--max-pages 7000` leaves 448 pages for busy hours:

```bash
docker compose exec app sh -c 'FI_PG_DSN="$FI_PG_READ" \
  FI_OBSERVED_BACKFILL_CH_URL="$FI_CH_URL" FI_OBSERVED_BACKFILL_CH_DATABASE="$FI_CH_DATABASE" \
  FI_OBSERVED_BACKFILL_CH_USERNAME="$CH_USERNAME" FI_OBSERVED_BACKFILL_CH_PASSWORD="$CH_PASSWORD" \
  exec fi-observed-catalog-backfill "$@"' backfill \
  --project <project UUID> --since 2026-01-01T00:00:00Z --until 2026-10-01T00:00:00Z \
  --apply --checkpoint /data/collector/backfill-<project UUID>.json --max-pages 7000
```

If it stops with "page budget reached", run the exact same command again: it
resumes from the checkpoint. Repeat until its last line says
`"scan_complete": true`. Rerunning over a range already indexed is harmless.
On Helm, run the same binary from the
`futureagi/fi-collector` image with the collector's environment; see
[fi-collector/PROPERTY_CATALOG_OSS.md](fi-collector/PROPERTY_CATALOG_OSS.md)
for every option.

---

## Production hardening

- **Docker Compose:** [`deploy/README.md`](deploy/README.md) is the production
  guide: the production overlay (`deploy/docker-compose.production.yml`,
  layered on `docker-compose.distributed.yml`), required secrets, topologies,
  reverse proxy and TLS, backups, upgrades and the pre-flight checklist.
- **Kubernetes:** the [Helm chart](deploy/helm/futureagi/README.md), with
  external datastores.
- **Either way:** work through the
  [production checklist](https://docs.futureagi.com/docs/self-hosting/production/checklist),
  pin image versions ([Tags](https://docs.futureagi.com/docs/self-hosting/images#tags)), and decide on
  [telemetry](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry).

---

Questions, bugs or contributions: <https://github.com/future-agi/future-agi/issues>.

### Passkeys (WebAuthn)

On a stock self-hosted install at `http://localhost:3000`, passkey registration derives `WEBAUTHN_ORIGIN` automatically (`WEBAUTHN_ORIGIN` -> `FRONTEND_BASE_URL` -> `FRONTEND_URL` -> `APP_URL` -> `http://localhost:3000`) and derives `WEBAUTHN_RP_ID` from its hostname. For public domains, set `FRONTEND_URL` (for example `https://app.example.com`). When exposing the UI behind an additional proxy origin (such as `http://localhost:3080`), set `WEBAUTHN_ALLOWED_ORIGINS=http://localhost:3080`.
