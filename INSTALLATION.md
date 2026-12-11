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
  - [Experiments: Your code (run your own agent)](#experiments-your-code-run-your-own-agent)
- [Configuration](#configuration)
  - [Secrets that must be changed](#secrets-that-must-be-changed)
  - [Ports reference](#ports-reference)
- [Telemetry and outbound connections](#telemetry-and-outbound-connections)
- [Services and what they do](#services-and-what-they-do)
- [Omega gateway (optional)](#omega-gateway-optional)
- [Configuring LLM providers](#configuring-llm-providers)
- [Email](#email)
- [Webhooks to private destinations](#webhooks-to-private-destinations)
- [Upgrading](#upgrading)
  - [Automatic updates (opt-in)](#automatic-updates-opt-in)
- [Backups](#backups)
- [Troubleshooting](#troubleshooting)
- [Production hardening](#production-hardening)

---

## Quick start

```bash
git clone https://github.com/future-agi/future-agi.git
cd future-agi
./bin/install          # Windows (PowerShell): .\bin\install.ps1
```

This installs the **Standalone** setup: four containers (the app, Postgres,
ClickHouse and the code executor) from images published on Docker Hub, about
800 MB to download, plus about 185 MB for the code executor.
Give Docker 2 CPUs and 4 GB of memory (3 GB is the minimum). For one container
per service, run `./bin/install --distributed` instead; see
[Deployment modes](#deployment-modes). Choose before you add data: there is
no supported way to move a Standalone install's data to Distributed or Helm
later (see [Switching](#switching-between-standalone-and-distributed)). On a
branch other than `main`, add `--from-source`; see
[Installing a branch from source](#installing-a-branch-from-source).

`bin/install` does five things:

1. Copies `.env.example` to `.env` if missing, generates the secrets of a fresh
   install (see [Secrets](#secrets-that-must-be-changed)) and records the
   setup. Nothing else in `.env` is required for a local install.
2. Checks the host ports, the Docker VM's memory, CPUs and architecture, and
   that Docker can see the checkout. On a Linux host with AppArmor, it loads
   the code sandbox's security profile, which asks for `sudo`; see
   [Loading the AppArmor profile](#code-evals-and-the-sandbox).
3. Pulls the images, or builds them with `--from-source`.
4. Starts the stack with `docker compose up -d`.
5. Waits until the API (`http://localhost:8000/health/`) and, in Standalone,
   the UI (`http://localhost:3000`) answer, then creates the first account it
   asked you for. Before asking for that account's email, it shows what
   [deployment telemetry](#telemetry-and-outbound-connections) sends and how
   to opt out.

The first boot sets up the databases and takes a few minutes (on a slow or busy
host, its migrations alone can take over half an hour). In Standalone,
<http://localhost:3000> meanwhile shows a **Future AGI is starting** page with the
current phase, and the API answers `503` with
`{"status": "starting", "phase": "..."}`. `docker compose logs -f app` starts
with a summary of the configuration (setup, version, URLs, which integrations
are on, telemetry) and ends with `Future AGI is ready in ...`.

For production, do not rely on local-only defaults. See [Production hardening](#production-hardening).

Useful flags:

| Flag                   | What it does                                                                                                                                                                                                                                                                                       |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--distributed`        | Install the Distributed setup (`docker-compose.distributed.yml`). Recorded in `.env`, so later runs keep it. Refused for a project that already holds a Standalone install.                                                                                                                        |
| `--from-source`        | Build the images from this checkout instead of pulling them. See [Installing a branch from source](#installing-a-branch-from-source).                                                                                                                                                              |
| `--force`              | Continue past a failed preflight check (Docker memory, path visibility, architecture).                                                                                                                                                                                                             |
| `--skip-user-creation` | Skip the first-account prompt. Run the `create_user` command later.                                                                                                                                                                                                                                |
| `--no-up`              | Write `.env` only; don't start the stack.                                                                                                                                                                                                                                                          |
| `--wipe-volumes`       | Stop this project and delete its volumes, then install fresh. **Deletes data.** The setup stays the same unless you also pass `--distributed`.                                                                                                                                                     |
| `--new-instance`       | Next to an existing install, start an isolated copy (`futureagi-2`, ...) instead.                                                                                                                                                                                                                  |
| `-y`                   | Non-interactive. Reads `FAGI_ADMIN_EMAIL`, `FAGI_ADMIN_NAME` and `FAGI_ADMIN_PASSWORD` for the first account.                                                                                                                                                                                      |
| `--auto-update MODE`   | After the stack is ready, opt in once to automatic updates: `apply`, `download` or `notify` (Standalone with published images only; refused with `--no-up`, `--from-source` and `--distributed`). Runs `./bin/update setup --mode MODE --yes`. See [Automatic updates](#automatic-updates-opt-in). |
| `--no-telemetry`       | Turn deployment telemetry off: writes `FUTURE_AGI_TELEMETRY_DISABLED=true` to `.env` before anything starts. See [Telemetry](#telemetry-and-outbound-connections).                                                                                                                                 |

On Windows, `.\bin\install.ps1` takes the same options as `-Distributed`,
`-FromSource`, `-Force`, `-SkipUserCreation`, `-NoUp`, `-WipeVolumes`,
`-NonInteractive` and `-NoTelemetry`.

`bin/install` exits `1` when the stack came up but your first account could not
be created, so an unattended run fails loudly instead of pointing you at a login
you cannot use. Skipping account creation still exits `0`. It exits `3` when the stack is up but an
automatic-update opt-in could not be completed.

When the installer prints **Future AGI is up**, it lists the next steps and:

- **UI**: <http://localhost:3000>
- **API**: <http://localhost:8000>
- **Traces** (OTLP/HTTP): <http://localhost:4318>, this machine only (or
  `FI_COLLECTOR_PUBLIC_URL` when you set one)
- **LLM gateway**: <http://localhost:8090>

To open the UI from another device, see
[Opening the UI from another machine](#opening-the-ui-from-another-machine).

### Create your first account

If you skipped the prompt at install time, create the account from the command
line. The service is `app` in Standalone and `backend` in Distributed:

```bash
docker compose exec app python manage.py create_user       # Standalone
docker compose exec backend python manage.py create_user   # Distributed
```

You are asked for your email, full name and password. Then sign in at
<http://localhost:3000>. To pass them non-interactively, pipe the password in
instead of putting it on the command line, where every process in the
container can read it:

```bash
printf '%s\n' "$PASSWORD" | docker compose exec -T app python manage.py create_user \
  --email you@example.com \
  --name "Your Name"
```

On Helm: `kubectl -n futureagi exec -it deploy/futureagi-backend -c backend -- python manage.py create_user`.

### Seed the demo workspace

A new organization opens with a demo project, traces and a dataset, made from
synthetic fixtures, so a first walk through the product does not start empty.
Sign-up (SSO and Marketplace included), creating an organization in the app,
`create_user` and the Helm chart's first admin record this seed. An
organization made another way, such as one created for end-to-end tests,
starts empty. To seed it after install, run `seed_demo_workspace` as an
operator job. Name the organization with `--org <uuid>`, `--admin-email
<email>` (the organization whose default workspace that Owner or Admin works
in) or `--first-admin` (the earliest active Owner or Admin). `--wait
<seconds>` blocks until the seed finishes, and `--json` prints only
`{"org_id", "request_id", "status"}` on stdout (logs go to stderr). The
command never seeds an organization twice. If the seed is already in flight,
finished or stopped, it reports the seed's status and changes nothing; demo
data an earlier release seeded counts as finished. A stopped seed restarts
with `restart_demo_seeding`. `./bin/install` runs it for the admin account it
creates or finds, so a first run opens with the demo projects; a rerun reports
the existing seed and never seeds twice. With `NO_STARTUP_DB_MUTATIONS` set to
anything but `false` it skips the seed, and a failed seed never fails the
install: both print the command to run it again. To seed by hand:

```bash
docker compose exec -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false \
  app python manage.py seed_demo_workspace --first-admin --wait 300   # Standalone (backend in Distributed)
```

### Reset a password

With [email](#email) configured, "Forgot password" on the sign-in page emails
a reset link. It answers the same whether or not the address has an account.

Without email, "Forgot password" answers with the command an administrator
runs to set a new password:

```bash
docker compose exec app python manage.py reset_password --email you@example.com       # Standalone
docker compose exec backend python manage.py reset_password --email you@example.com   # Distributed
kubectl -n futureagi exec -it deploy/futureagi-backend -c backend -- \
  python manage.py reset_password --email you@example.com                             # Helm
```

You are asked for the new password. To supply it non-interactively, pipe it
in as for `create_user`:

```bash
printf '%s\n' "$PASSWORD" | docker compose exec -T app python manage.py reset_password --email you@example.com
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
docker compose up -d                              # Standalone
```

For Distributed, uncomment `COMPOSE_FILE=docker-compose.distributed.yml` in
`.env` first, or pass `-f docker-compose.distributed.yml` to every command.

Only `./bin/install` generates secrets. When you copy the file by hand, set the
keys listed under [Generated by the installer](https://docs.futureagi.com/docs/self-hosting/configuration/reference#1-generated-by-the-installer)
before the first `docker compose up`. Otherwise the stack runs on defaults that
are published in this repository (`MINIO_ROOT_PASSWORD` even arrives as the
literal placeholder `CHANGEME-set-by-bin-install`). Anyone who knows the
published `SECRET_KEY` can forge sign-in tokens for
this stack. With `ENV_TYPE` other than `local` or `test`, the app refuses to
start on the published `SECRET_KEY` or `FI_API_SECRET_PEPPER` default. The
collector also refuses the published pepper outside `local` or `test`; unset
or empty `ENV_TYPE` selects local behavior there. Before exposing the stack
beyond your own machine, use `./bin/install` for a fresh install or set real
secrets yourself.

`AGENTCC_ADMIN_TOKEN` is the exception: a stack never runs on its published
default. On Distributed the gateway will not start on it (nor on an empty,
short or placeholder token) and the app's gateway admin endpoints refuse it,
so set it in `.env` first (see below). On
Standalone the gateway and the app share the `app` container, so a gateway that
will not start takes the whole container down with it; to prevent that, an
empty token or the published default is replaced by a random one on every
start. Set one in `.env` to call the admin API from outside the container.

`AGENTCC_INTERNAL_API_KEY` is the other exception. The app calls the LLM
gateway with it, and the gateway lets it use the providers configured with your
own keys (`OPENAI_API_KEY` and the rest) on its published port; left empty in
`.env`, the compose files fall back to a default published in this repository.
On Distributed the gateway will not start on that default (nor on an empty or
blank key, a `CHANGEME-` placeholder or any key containing a published
default), so set it in `.env` first. On Standalone such a key is replaced by a
random one on every start: nothing stores it, and the app and the gateway share
the `app` container. A key that only the gateway's Unicode-aware check refuses,
such as one made only of no-break spaces, is not replaced and stops the
container. Set one in `.env` to call the gateway with it from outside
the container, or from a one-off `docker compose exec app ...` or
`docker compose run app ...` command, which sees the value in `.env` (or the
compose default), not the one made at start.

To make a value for either, run this in a shell and paste what it prints (64
hex characters) after the `=` on that key's line in `.env`:

```bash
openssl rand -hex 32
```

`.env` is read as plain text and does not run commands: `$(openssl rand -hex 32)`
written there stays those characters, which anyone reading this page knows, and
the gateway refuses them; on Standalone, `bin/start` replaces them in
`AGENTCC_INTERNAL_API_KEY` with a random key on every start instead.

---

## Prerequisites

| Requirement           | Standalone                               | Distributed               | Notes                                                                                                                                                                               |
| --------------------- | ---------------------------------------- | ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Docker Engine         | 24.0+                                    | 24.0+                     | Docker Desktop, Colima or OrbStack on macOS and Windows, or Docker Engine on Linux                                                                                                  |
| Docker Compose        | v2.24+                                   | v2.24+                    | `docker compose version` should print v2.x or later. `./bin/update` does not run on v2.25.0                                                                                         |
| CPU                   | 2 vCPU                                   | 4+ vCPU                   |                                                                                                                                                                                     |
| Docker memory         | 4 GB (3 GB minimum); idles at about 1 GB | 12–16 GB (6 GB minimum)   | The Docker VM's memory, not the host's. `bin/install` measures it                                                                                                                   |
| Disk                  | 10 GB free                               | 20 GB free                | Images plus data; data grows from there                                                                                                                                             |
| Linux user namespaces | needed by `code-executor`                | needed by `code-executor` | `code-executor` is not privileged, but code evals fail where Ubuntu 23.10+ or Docker `userns-remap` block them. Where AppArmor is on, load `deploy/apparmor/fa-code-executor` first |
| Architecture          | `linux/amd64` or `linux/arm64`           | same                      | See the Apple Silicon note below                                                                                                                                                    |
| Docker Buildx         | for `--from-source` only                 | for `--from-source` only  | `--from-source` builds with `docker compose build`, which needs Buildx (`docker buildx version`). Docker Desktop includes it; on Linux install `docker-buildx-plugin`               |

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

|                 | Standalone                                                                                                                                   | Distributed                                                                                                                                                                                          |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Containers      | 4 (+1 per optional profile)                                                                                                                  | 31: 22 long-running services and 9 one-shot setup jobs (`COMPOSE_PROFILES=all` adds 10)                                                                                                              |
| First download  | about 800 MB: `futureagi/standalone` + `postgres:16` + `clickhouse-server:25.3-alpine`; `code-executor` about 185 MB. `ml` adds about 450 MB | the Future AGI images, with the [default backend variant](https://docs.futureagi.com/docs/self-hosting/images#backend-variants), plus Postgres, ClickHouse, Redis, MinIO, Temporal, Kafka and PeerDB |
| Disk for images | about 2.5–3 GB unpacked                                                                                                                      | several GB more; keep 20 GB free                                                                                                                                                                     |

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
| Containers                                                   | 4: `app`, `postgres`, `clickhouse`, `code-executor` (+1 per optional profile)                                                                                        | 31: 22 services and 9 one-shot jobs (`all` profile: +10)                                    | One Deployment per service and a bootstrap Job; datastores external (default) or bundled                                               |
| Hardware                                                     | 2 vCPU, 4 GB (3 GB minimum); idles at about 1 GB                                                                                                                     | 4+ vCPU, 12–16 GB (6 GB minimum)                                                            | Evaluation: about 4 CPUs and 8 GiB free. Production: per service, see [Sizing presets](deploy/helm/futureagi/README.md#sizing-presets) |
| Workflow engine                                              | Temporal dev server (SQLite) inside `app`; the worker runs in the API process                                                                                        | Temporal server on Postgres; one all-queue worker, per-queue workers with the `all` profile | Your Temporal (or a bundled dev server); all-queue worker plus optional per-queue Deployments                                          |
| Postgres → ClickHouse sync                                   | In-process outbox                                                                                                                                                    | PeerDB                                                                                      | In-process outbox                                                                                                                      |
| Observed-attribute suggestions in filters, widgets and tasks | On: the collector writes them directly                                                                                                                               | On: through Kafka                                                                           | On: the collector writes them directly                                                                                                 |
| Model serving                                                | Optional (`ml` profile)                                                                                                                                              | Always on                                                                                   | Optional (`serving.enabled`)                                                                                                           |
| Code-eval sandbox                                            | nsjail `code-executor`, as in Distributed: Python and JavaScript, unprivileged, needs user namespaces. See [Code evals and the sandbox](#code-evals-and-the-sandbox) | nsjail `code-executor` (unprivileged)                                                       | Off by default: custom code evals are refused while the sandbox is off                                                                 |
| Omega gateway (`/omega/api`)                                 | Not started; start it yourself: [Omega gateway (optional)](#omega-gateway-optional)                                                                                  | Not started; start it yourself: [Omega gateway (optional)](#omega-gateway-optional)         | With `omega.enabled`; see [Omega gateway (optional)](#omega-gateway-optional)                                                          |
| Scaling                                                      | One machine                                                                                                                                                          | Per service, on one machine                                                                 | Per service, with autoscaling                                                                                                          |
| Use it for                                                   | Laptops, evaluation, a small team on one VM (a few people working at once)                                                                                           | High volume on one large host; the [production overlay](deploy/README.md)                   | Production on Kubernetes                                                                                                               |

### Standalone (default)

`docker-compose.yml` runs four containers. Everything that is not a database
or the code-eval sandbox (`code-executor`) lives in the single `app`
container (image `futureagi/standalone`), under a process supervisor: the
Django API with the Temporal worker in the same process, a Temporal dev
server, Redis, object storage, the trace collector, the LLM gateway and
nginx serving the UI. Each start
runs one bootstrap step (migrations when needed, system evals, the ClickHouse
schema, Temporal schedules) before the API opens.

```bash
./bin/install                                    # or: docker compose up -d
docker compose ps
docker compose logs -f app
```

Postgres, ClickHouse and `code-executor` publish no host ports. The optional
`ml` profile adds a container; set it in `.env` and run `./bin/install` (or
`docker compose up -d`) again:

```bash
COMPOSE_PROFILES=ml               # model serving: embeddings, model-based evals
```

- **`ml`** adds `serving`, the embedding model server behind embedding-based
  evals and knowledge bases (and Error Feed clustering, which needs an
  Enterprise Edition license). Without it those features report
  that model serving is not deployed; everything else works. It needs a few
  more GB of memory once its models load. The image runs PyTorch on the CPU.
  On a host with an NVIDIA GPU, set `SERVING_VERSION=<version>-gpu` (or
  `latest-gpu`) in `.env` for the CUDA build (`linux/amd64` only, about 3.3 GB)
  and give the container the GPU in a `docker-compose.override.yml`
  (`deploy.resources.reservations.devices`).
- **`sandbox`** is no longer a profile: `code-executor` starts with the stack.
  If `COMPOSE_PROFILES` in `.env` still lists it, `bin/start` points the app at
  `code-executor-nsjail`, another name for the same container.

To turn a profile off, remove it from `COMPOSE_PROFILES` in `.env`, run
`docker compose up -d`, then remove its container yourself. Compose leaves the
containers of a profile that is no longer active running, and
`--remove-orphans` does not count them as orphans, so `serving` keeps running:

```bash
docker compose --profile ml rm -sf serving              # after turning ml off
```

#### Code evals and the sandbox

**Hosts where code evaluations do not run.** The code executor isolates each
run with nsjail, which needs Linux user namespaces inside its container. On a
host that blocks them, the executor starts but every code evaluation fails
with "The code sandbox could not start a run on this host"; everything else in
Future AGI works. Two host settings block them today: Ubuntu 23.10 and later
restrict unprivileged user namespaces by default
(`kernel.apparmor_restrict_unprivileged_userns=1`), and a Docker daemon
configured with `userns-remap` puts every container inside a remapped user
namespace. `./bin/install` names either one before it pulls or starts the stack.

**The executor's API token.** The code executor runs a request only when it
carries the deployment's `CODE_EXECUTOR_API_TOKEN`, which the app sends on every
call; without a token of its own (at least 32 characters) it refuses every
request, its health check included, and no code evaluation runs. `./bin/install`
and `deploy/setup.sh` generate it into the environment file, and the Helm chart
into its Secret (with `secrets.existingSecret`, add the key there). Set the same
value on the app and the executor. No eval run can read it: the executor reads
it once at start and removes it from its environment, and runs cannot reach the
executor's API.

**Execute Custom Code columns.** A dataset column that runs a customer's
Python needs nsjail: it runs only in the `code-executor`, with no network at
all and with the sandbox required, and an install where nsjail cannot start
a jail refuses it (the column ends with the sandbox setup message). It is off
by default. The deployment switch `CUSTOM_CODE_COLUMNS_ENABLED` (default
`false`) turns it on, and `CUSTOM_CODE_EVALS_PAUSED` still stops it when set.

**What a code evaluation's code can do.** A code evaluation runs in the
`code-executor` with the executor's default network, `egress`
(`futureagi/code-executor/server.py`):

- **Files.** nsjail binds the container's file system read only and gives each
  run its own empty, size-capped temporary mounts, which go away when the run
  ends (`_jail_mounts` in `server.py`): `/tmp` and `/dev/shm` (16 MB each),
  `/sandbox/scripts` (64 KB; the run's script is bound read only in it) and
  `/proc` (4 KB). Code can write files there; a write anywhere else fails with
  "Read-only file system".
- **File access.** The run is the unprivileged uid 65534, under the
  `fa-code-executor` AppArmor profile by default. Opening a file that user may
  not open fails with "Permission denied" (or "Operation not permitted"), for
  a read as for a write.
- **Network.** The nftables policy in `futureagi/code-executor/egress_guard.py`
  lets the run look up names through the container's resolvers and connect to
  public internet addresses on `CODE_EXECUTOR_EGRESS_PORTS` (default `80,443`).
  It refuses private, local and other non-public addresses, including the
  ranges in `CODE_EXECUTOR_INTERNAL_CIDRS`, and every other port. Neither the
  seccomp nor the AppArmor profile blocks a TCP or UDP connection.

When the code fails on one of these, the eval says so with a fixed sentence
(error code `sandbox_policy_blocked`, `kind` `file_write`, `file_access` or
`network`) and never shows the code's own error text. A network call that
fails because a host name does not resolve or a host cannot be reached is
reported as `network` too: the error does not say whether the sandbox refused
it.

**Confinement: the `fa-code-executor` seccomp and AppArmor profiles.** The
`code-executor` container runs under two profiles kept in this repository.
[`deploy/seccomp/README.md`](deploy/seccomp/README.md) lists what each one
allows and denies, and why.

- **seccomp:** `deploy/seccomp/fa-code-executor.json`. This is Docker's default
  allowlist with these changes:

  - the capability-dependent rules are gone, along with `ptrace`,
    `process_vm_readv`/`process_vm_writev`, `name_to_handle_at`, non-native
    architectures, and socket families other than Unix, IPv4, IPv6 and
    netlink;
  - nsjail's `clone`, `mount`, `umount2`, `pivot_root` and `sethostname` are
    added;
  - `clone3` answers `ENOSYS`.

  Compose reads the file when it creates the container, so the host installs
  nothing for it.

- **AppArmor:** `deploy/apparmor/fa-code-executor`. It is an enforcing profile:
  Docker's `docker-default` plus what nsjail needs (`userns`, the jail's
  mounts, `pivot_root`, and five named capabilities). It refuses every other
  capability, ptrace attach, and writes to the kernel's `/proc` and `/sys`
  interfaces.

  Unlike the seccomp file, it must be loaded into the Docker host's kernel
  before the container can start. Where AppArmor is off (Docker Desktop on
  macOS and Windows, most RHEL and Fedora hosts), Docker ignores the setting.

**Loading the AppArmor profile.** On a Linux host with AppArmor on (Ubuntu,
Debian and their derivatives), `./bin/install` loads the profile for you in its
**Code sandbox security profile** step, before it pulls or starts the stack.
The step does these things in order, and stops at the first that fails:

1. It checks that `deploy/apparmor/fa-code-executor` is a regular file (not a
   symbolic link) whose raw bytes have the sha256 on its line in
   `deploy/apparmor/SHA256SUMS`, and, in a git checkout, the sha256 of the
   copy committed at `HEAD` (its git blob, read with `git cat-file`, so no git
   filter the checkout configures runs). If the file does not match, or cannot
   be checked, it says `Not loading ...` and runs nothing as root.
2. It installs the file as `/etc/apparmor.d/fa-code-executor.new`
   (`install -m 0644 -o root -g root /dev/stdin ... < deploy/apparmor/fa-code-executor`:
   the installer's own shell opens the file, checks that what it opened is
   still the regular file it checked, and `install` reads that open file, so
   no command run as root is given the path) and checks that copy against the
   same sha256. A copy that does not match is removed (or, if it cannot be,
   the step says so), nothing is loaded, and the
   `/etc/apparmor.d/fa-code-executor` already there stays as it was. A
   `fa-code-executor.new` left by an earlier run is removed first, and an
   install that fails midway removes what it wrote.
3. It renames the checked copy over `/etc/apparmor.d/fa-code-executor`
   (`mv -f`), so AppArmor loads it again at every boot.
4. It loads it: `apparmor_parser -r -W /etc/apparmor.d/fa-code-executor`.
   A second install reloads it without error.
5. It confirms the kernel lists `fa-code-executor` in enforce mode.
6. It reads `kernel.apparmor_restrict_unprivileged_userns` and reports its
   value. It never writes it. Where it is `1`, the profile's `userns` rule is
   what lets the jail start.

Steps 2 to 4 need root. Run as root, the step calls `install`, `mv` and
`apparmor_parser` directly. Otherwise it uses `sudo`, and on a terminal `sudo`
asks for your password. With `-y`, or with no terminal, it uses `sudo -n`,
which cannot ask: where `sudo` needs a password the step says so, prints
`Run by hand:` with each `sudo` command, and the install goes on to the check
below. Nothing else on the host changes.

To run the step yourself, from the checkout or any directory:

```bash
sudo bash bin/lib/sandbox-profile.sh
```

After the profile loads, a `code-executor` that was already running must be
recreated, because Docker applies a profile only when a container starts; the
step does it for you, recreating only that service with `docker compose up -d
--force-recreate --no-deps code-executor` (it prints that command to run by
hand if the recreate fails).

On macOS and Windows (Docker Desktop runs the containers in its own VM) and on
Linux without AppArmor, the step prints one line and loads nothing. It also
loads nothing when `CODE_EXECUTOR_APPARMOR_PROFILE` names another profile.
Where `apparmor_parser` is not installed, it says to install the `apparmor`
package and then run the command above.

**Skipping the step.** `./bin/install --skip-sandbox-profile` (or
`SKIP_SANDBOX_PROFILE=1 ./bin/install`) loads nothing. Until the profile is
loaded on the host, Docker cannot start the `code-executor` container, so code
evaluations will not run. Load it later with the command above, or re-run
`./bin/install`.

**After a reboot.** The profile is installed in `/etc/apparmor.d`, so it is
loaded again at boot and nothing needs re-running.

Docker cannot start the `code-executor` container under a profile that is not
loaded. So when the configured profile (`CODE_EXECUTOR_APPARMOR_PROFILE`,
default `fa-code-executor`) is not loaded on this host, `./bin/install` stops
before it pulls or starts the stack and says so.

**The setup check.** The **Code execution sandbox** row of the first-run setup
screen sends the sandbox one real test evaluation and passes only when it
returns the expected result. When the profile is not loaded, the row names
`sudo bash bin/lib/sandbox-profile.sh`, or re-running
`./bin/install`; see
[Pre-flight says Code execution sandbox failed](#pre-flight-says-code-execution-sandbox-failed).

**If you loaded `fa-code-executor` before this release.** The profile of that
name used to leave the executor unconfined and add only `userns`. A host that
loaded it then still has that version, and the install accepts it because the
name matches. Run `./bin/install` again: its step replaces the loaded profile, and
overwrites a copy of the old one in `/etc/apparmor.d`, so the old version does
not load again at the next boot.
`sudo grep fa-code-executor /sys/kernel/security/apparmor/profiles` should
then print `fa-code-executor (enforce)`, not `(unconfined)`.

**The enforcing profile is not yet qualified on a live host.** It was written
and reviewed against the nsjail and executor sources. It has not been loaded
or run on a host with AppArmor on. That step is still to be done. If code
evaluations fail under it, the reason is in `docker compose logs
code-executor` and the host's audit log. Switch to the relaxed profile below
and report the denial.

**Opting out.** Set one of these in `.env`, then run
`docker compose up -d code-executor`:

- `CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor-relaxed`: unconfined, plus
  the `userns` rule. This is what `fa-code-executor` was before this release.
  On a stock Ubuntu 24.04 host with Docker from Ubuntu's own packages, a
  Python code evaluation returned a score under it. JavaScript has not been
  measured there. Load it first, the same way as above:
  `sudo install -m 0644 deploy/apparmor/fa-code-executor-relaxed /etc/apparmor.d/fa-code-executor-relaxed`,
  then `sudo apparmor_parser -r /etc/apparmor.d/fa-code-executor-relaxed`.
- `CODE_EXECUTOR_APPARMOR_PROFILE=unconfined`: no AppArmor profile. On a host
  that restricts unprivileged user namespaces (Ubuntu 23.10 and later), code
  evaluations then fail.
- `CODE_EXECUTOR_SECCOMP_PROFILE=unconfined`: no seccomp filter on the
  container. Each run's own filter still applies (below).

The repository's CI and e2e runners set `CODE_EXECUTOR_APPARMOR_PROFILE=unconfined`
until they load the profile. Neither profile helps on a Docker daemon
configured with `userns-remap`, where code evaluations still do not run.

**The per-run filter is still required.** The container's seccomp filter
cannot tell nsjail from the code it runs, so the namespace calls nsjail needs
are open to the code as well, as far as that filter goes. Each run therefore
gets its own seccomp filter (`egress_guard.py`). It refuses `unshare`,
`setns`, `clone` with `CLONE_NEWUSER`, `clone3`, and every socket that is not
IPv4 or IPv6.

**The executor image.** By default Compose runs
`futureagi/code-executor:<version>@sha256:<digest>`. That is the image pinned in
`deploy/code-executor-image.json`, which records its source revision; see
[Code executor image pin](#code-executor-image-pin). A
tag-only `CODE_EXECUTOR_VERSION` (`local`, or a release tag) runs by tag.

Custom code evals run user-written Python or JavaScript in
`code-executor`, not in the `app` container. The executor runs as an
unprivileged user (uid 65534) with a read-only root filesystem, without
`privileged: true`, under the `fa-code-executor` seccomp and AppArmor
profiles above. It holds `NET_ADMIN` only while it sets up its network
policy at start, then drops every capability before it accepts a run. Each
run gets its own nsjail jail: its own process, mount, user, IPC, UTS and
cgroup namespaces; a read-only view of the filesystem with a 16 MB `/tmp`;
address-space, CPU-time, file-size and open-file limits; and a wall-clock
limit.

A request can ask for more: `network: "none"` runs the jail with an empty network
namespace and no egress guard, and `require_sandbox: true` refuses the run (error
code `SANDBOX_REQUIRED`) instead of using the subprocess fallback. nsjail is
required for both: a host without it cannot run such requests.

Eval code can open connections only to public addresses on ports 80 and 443
(`CODE_EXECUTOR_EGRESS_PORTS`), plus DNS on port 53 to the container's
resolvers. Private, loopback, link-local and other reserved addresses are
refused, which covers the other containers on a Docker network with private
addresses. List any internal network with public addresses in
`CODE_EXECUTOR_INTERNAL_CIDRS`. The executor sets up this policy before it
serves anything; if it cannot, it exits with `EGRESS_POLICY_UNAVAILABLE` in
`docker compose logs code-executor`, and no code eval runs.

Distributed runs the same `code-executor` with the same container settings.
Eval code can still reach the internet on those ports, so it can send the
data an eval is given anywhere: on an install that holds sensitive data, keep
code-eval authorship to people you trust with that data.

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

The UI, gateway and serving ports listen on all interfaces; the API, the
code-executor and the data stores on `127.0.0.1` (the API unless
`BACKEND_BIND` widens it; see
[Host ports](https://docs.futureagi.com/docs/self-hosting/configuration/reference#host-ports)). Put a reverse proxy in front for HTTPS in
any non-laptop deployment. For production on Compose, layer the
[production overlay](deploy/README.md) on this file.

`code-executor` runs on its own Compose network, `executor`
(`<project>_executor`), which only the backend and the Temporal workers join
besides it. Temporal and the data stores are only on the default network,
which `code-executor` is not on. Code evals keep outbound access, so they can
still fetch URLs, and reach whatever is published on the host's interfaces
(the UI, API and gateway ports) as any other client would. On Linux Docker
Engine the loopback-only ports (Temporal and the data stores) are not
reachable from containers. On Docker Desktop and Colima the host can be
reached from containers. `code-executor` maps `host.docker.internal` and
`gateway.docker.internal` to itself, which only stops those names resolving
to the host; it does not block the host's address, so Docker Desktop and
Colima installs are not isolated this way. Run production on Linux Docker
Engine, where the loopback ports stay host-only.

Outbound access from code evals is not restricted: they can reach cloud
metadata endpoints, listeners the host publishes on all interfaces
(`0.0.0.0`), and anything else on the host's LAN or VPC. Restrict egress at the
host or network level if your environment needs it.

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

> **Self-hosted tracing:** Set `FI_BASE_URL` to this install's API address and `FI_TRACES_URL` to its trace collector before or together with `FI_API_KEY` and `FI_SECRET_KEY`.
>
> Give both addresses without a path, for example `http://localhost:8000` and `http://localhost:4318` on the Compose host. Otherwise, trace content and both keys go to Future AGI cloud.
>
> fi-instrumentation-otel 1.5.0 and later and @traceai/fi-core 1.4.0 and later send spans to `FI_TRACES_URL` and API calls, such as evals, to `FI_BASE_URL`. Omega and earlier traceAI versions read only `FI_BASE_URL`, so for them set `FI_BASE_URL` to the collector.
>
> By default, Compose publishes ports 8000 and 4318 only on loopback; containers and remote clients need addresses they can reach.

Then open <http://localhost:3000>. SDKs on this machine use
`FI_BASE_URL=http://localhost:8000` for the API (the `futureagi-backend`
port-forward above) and `FI_TRACES_URL=http://localhost:4318` for traces (the
`futureagi-fi-collector` port-forward), as in the README's Quickstart and the
[Your code experiment runner](docs/experiments/your-code.md). Omega uses
`FI_BASE_URL=http://localhost:4318`. On Docker Desktop, k3s or OrbStack,
`examples/local.yaml` publishes the same ports on localhost without
port-forwards.

Verify the chart before you install it: it is signed keylessly by the
release workflow and carries a build provenance attestation. The chart
README's [Verify](deploy/helm/futureagi/README.md#verify) section has the
commands.

Until a release that contains the chart ships, the registry has no versions.
Install from this checkout instead, with images built from the same branch
and pushed where the cluster can pull them:

```bash
helm install futureagi deploy/helm/futureagi \
  -f deploy/helm/futureagi/examples/bundled.yaml \
  --set image.registry=<registry> --set image.tag=<tag> \
  --namespace futureagi --create-namespace --timeout 20m
```

No image published before this chart contains its bootstrap command, so
with those the bootstrap job fails with `Unknown command: 'bootstrap_install'`.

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
(`deploy/standalone/Dockerfile`), and in both setups the code-evaluation
sandbox `futureagi/code-executor:local` (`futureagi/code-executor`; when the
base image its Dockerfile pins is not published yet, that base is built first
from `Dockerfile.base`). It writes `FUTURE_AGI_VERSION=local` and
`CODE_EXECUTOR_VERSION=local` to `.env` (Distributed also gets
`FRONTEND_VERSION`, `AGENTCC_GATEWAY_VERSION` and `FI_COLLECTOR_VERSION=local`)
and never tries to pull those images.

- The builds are native, so this is also how you get arm64 images on Apple Silicon.
- The frontend build is memory-hungry: give Docker 8 GB while building. Expect
  the first build to take a while; later builds reuse Docker's cache.
- After `git pull`, run `./bin/install --from-source` again to rebuild.
- A later `./bin/install` without the flag keeps using the `local` images. To
  go back to published images, empty `FUTURE_AGI_VERSION` and
  `CODE_EXECUTOR_VERSION` (and, in Distributed, the three tags above) in `.env`
  and re-run `./bin/install`.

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
`rabbitmq`, `localizer` and `pii` extras, `uv`, git and Debian's ffmpeg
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
| Prompt optimization (Optuna, GEPA)                                                                                                                                                                                                | `prompt-opt`                  |
| Vector-DB dataset columns (Pinecone, Qdrant, Weaviate, Chroma)                                                                                                                                                                    | `vectordb`                    |
| Vertex AI partner models (Claude, Llama, Mistral, Jamba and Codestral on Vertex), Model Garden, Gemma and PaLM, and Vertex tracing. Gemini, Imagen and embeddings on Vertex work without it                                       | `gcp`                         |
| Hosted agent runs on Daytona or E2B sandboxes                                                                                                                                                                                     | `sandbox`                     |
| RabbitMQ channel layer (`CHANNEL_LAYER_BACKEND=rabbitmq`)                                                                                                                                                                         | `rabbitmq`                    |
| Error localization with the Claude Agent SDK (`ERROR_LOCALIZER_BACKEND=claude_agent_sdk`, the default outside Standalone; needed to localize simulation call audio). Standalone runs the `legacy` localizer, which needs no extra | `localizer`                   |
| Stripe billing tooling, Celery Flower, LangChain (none are used by the open-source app)                                                                                                                                           | `billing`, `ops`, `langchain` |

**What happens without the extra:** most optional features fail with an
`ImportError` that names the missing extra and points here; some evaluation
and clustering paths degrade gracefully and log that the capability is
unavailable. Voice simulation is gated up front and returns a clear "not
available in this build" API error. Without `gcp` the model picker does not
offer the Vertex partner models. Without `sandbox`, hosted runs on Daytona or
E2B answer `501 sandbox_sdk_missing`. Standalone's slim backend has neither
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
built on top of the backend image, so rebuild it from the new tag:
`docker build -f deploy/standalone/Dockerfile --build-arg BACKEND_IMAGE=future-agi-backend:with-extras -t futureagi/standalone:local deploy/standalone`,
then set `FUTURE_AGI_VERSION=local`. Extra versions install from `uv.lock`, so
a rebuilt image gets the exact dependency resolution CI tests, not a fresh
re-resolve.

Installing every extra brings back the old "fat" image: several GB, most of it
the `ml` extra's PyTorch, which on `linux/amd64` pulls CUDA wheels. Only do
that if you need everything.

**Other build arguments** of `futureagi/Dockerfile.oss`. `IMAGE_VARIANT`
(`standard`, the default, or `slim`) sets the default of each one below; a
value you pass wins. Every image's build arguments are in
[Build arguments](https://docs.futureagi.com/docs/self-hosting/images#build-arguments).

| Build argument       | Default: standard / slim | What it changes                                                                                                                                                                                                                                                                                                                                                                                                                  |
| -------------------- | ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `FFMPEG_FLAVOR`      | `debian` / `minimal`     | `debian`: Debian's ffmpeg (about 145 MB more than `minimal`). `minimal`: a small LGPL `ffmpeg`/`ffprobe` build with the formats the app handles (WAV, MP3, Ogg/Opus, FLAC, AAC/M4A, AMR, WMA, WebM, MP4, H.264/HEVC/VP8/VP9, and more); an upload in an exotic codec (AV1, WavPack, ProRes) fails with "Decoder not found". `none`: no ffmpeg, so audio upload and conversion, video thumbnails and Deepgram speech-to-text fail |
| `WITH_GIT`           | `true` / `false`         | git (about 29 MB). Hosted agent runs from a GitHub source need it and otherwise answer `501 git_unavailable`                                                                                                                                                                                                                                                                                                                     |
| `SLIM_SITE_PACKAGES` | `0` / `1`                | `1` drops package test suites, type stubs, debug symbols and the Google API discovery documents the app does not call (about 63 MB); keep `0` for code that calls other Google APIs through `googleapiclient`                                                                                                                                                                                                                    |
| `NLTK_DATA_PROFILE`  | `full` / `minimal`       | `minimal`: the English NLTK data the app loads. `full`: every language and the legacy packages (about 100 MB more)                                                                                                                                                                                                                                                                                                               |
| `WITH_UV`            | `true` / `false`         | `uv` and `uvx` in the image, for images built on top of this one that install more packages                                                                                                                                                                                                                                                                                                                                      |

The model-serving image (`futureagi/model_serving/Dockerfile.oss`) takes
`TORCH_BACKEND`: `cpu` by default, `cu124` for the CUDA build that releases
publish as `futureagi/serving:<version>-gpu`.

### Experiments: Your code (run your own agent)

On builds that include the Python runner, **New experiment → Your code (SDK / CLI)**
lets users download `run_and_upload.py` and upload the results from their own
machine. There is no backend extra or administrator switch for the script. It
uses `FI_BASE_URL` for the API (normally `http://localhost:8000` on the Compose
host), not for the trace collector. See [How Your code works](docs/experiments/your-code.md).

Leave `VITE_SDK_PRERELEASE_INSTALL` unset for the normal runner. The PyPI
`futureagi` release does not include the `futureagi-py` command today; the
setting is only for testing a trusted release-candidate wheel that contains it.
See [For administrators](docs/experiments/your-code.md#for-administrators) for
image support, setup on Standalone, Distributed, and Helm, and verification.

---

## Configuration

**Nothing is required for a local install.** `./bin/install` creates `.env`
from [`.env.example`](.env.example) and fills in the secrets; every other key
has a working default. Every variable, its default, which setup reads it and
what goes wrong when it is wrong is in the
**[Configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)**;
[Environment variables](https://docs.futureagi.com/docs/self-hosting/configuration/environment#what-to-set-by-situation) has a table of what to
set, by situation:

| You want to...                                       | Set                                                                                                                                 |
| ---------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| Run LLM evals, the prompt playground, agent features | One provider key, e.g. `OPENAI_API_KEY` ([LLM providers](#configuring-llm-providers))                                               |
| Run your own Python agent in an experiment           | No deployment setting; see [Experiments: Your code](#experiments-your-code-run-your-own-agent).                                     |
| Open the UI from another machine or a domain         | `VITE_HOST_API`, `BACKEND_BIND`, `BASE_URL`, `FRONTEND_URL`, `APP_URL`, `MINIO_URL` ([below](#opening-the-ui-from-another-machine)) |
| Send invites and password resets by email            | `MAILGUN_API_KEY`, `MAILGUN_SENDER_DOMAIN`, `DEFAULT_FROM_EMAIL`, optionally `DEFAULT_REPLY_TO_EMAIL` ([Email](#email))             |
| Stop sending deployment telemetry                    | `FUTURE_AGI_TELEMETRY_DISABLED=true`, or `./bin/install --no-telemetry` ([Telemetry](#telemetry-and-outbound-connections))          |
| Control public sign-up on a self-hosted install      | `SIGNUP_MODE=invite_only` (default after first owner; `open` overrides; alias `AUTH_DISABLE_SIGNUP=true`), `SIGNUP_OSS_MAX_PER_IP_PER_DAY` |
| Go to production                                     | The [production checklist](https://docs.futureagi.com/docs/self-hosting/production/checklist)                                       |

### Self-hosted sign-up and sign-in methods

- **Public sign-up lock (`SIGNUP_MODE` / `AUTH_DISABLE_SIGNUP`):** By default (`SIGNUP_MODE=auto`), self-hosted installs accept public sign-up only until the first active **Owner** account exists, then automatically lock to `invite_only` (hiding the Sign up link and refusing `POST /accounts/signup/` with `403 SIGNUP_DISABLED`). Add teammates through **Settings → Team** invitations or `manage.py create_user`. Set `SIGNUP_MODE=open` to keep public sign-up open (rate-limited per client IP by `SIGNUP_OSS_MAX_PER_IP_PER_DAY`, default `20`/day), or `SIGNUP_MODE=invite_only` / `AUTH_DISABLE_SIGNUP=true` to keep public sign-up closed even before an owner exists.
- **Sign-in methods per edition:** Standalone/OSS offers **Email + Password** and **Sign in with Passkey** (whenever the browser supports WebAuthn; register passkeys under **Profile → Security**). Google, GitHub, and SAML/SSO sign-in buttons appear on Enterprise/Cloud deployments with those providers configured.
- **Password changes:** Signed-in users can update their password directly under **Profile → Security → Change Password** (`POST /accounts/change-password/`), which immediately signs out all other active sessions.

Self-hosted MCP defaults on when gateway YAML `mcp.enabled` is absent and `AGENTCC_MCP_STATE_KEYS` is configured (explicit `false` keeps it off); without a key the gateway starts with MCP off and setup guidance, while explicit `true` requires a valid key under the default secure-state policy. Install and manual update create missing state keys and preserve existing keys shared across gateway replicas; hosted behavior is unchanged.

Docker Compose reads `.env` from the directory where you run it. Two lines
choose what runs: `COMPOSE_FILE` (unset: Standalone;
`docker-compose.distributed.yml`: Distributed) and `COMPOSE_PROFILES` (optional
services). `FUTURE_AGI_VERSION` is the tag of the Future AGI images: on
Standalone, empty uses the release tag pinned in `docker-compose.yml` (so the
app image always matches this compose file's dual-Redis `6379`/`6380` layout
instead of pulling a floating `:latest`); a release such as `v1.67.0` pins it
explicitly, and `local` means images built by `./bin/install --from-source`
(required on an unreleased checkout before that tag is published). After
changing `.env`, run `docker compose up -d`: it recreates the containers whose
settings changed and keeps the data.

The keys of Future AGI's own cloud service (`HUBSPOT_API_TOKEN`,
`SLACK_WEBHOOK_CHANNEL`, `POSTHOG_API_KEY`, ...) stay empty
on a self-hosted install: empty means the feature is skipped and nothing is
sent. See [Telemetry and outbound connections](#telemetry-and-outbound-connections).

### Secrets that must be changed

On a fresh install `./bin/install` generates the secrets and writes them to
`.env`. Without it, the compose files fall back to defaults that are published
in this repository, and so are the same on every install (for `CH_PASSWORD`,
no password at all), while the gateway (port 8090) listens on all interfaces,
and so does the API (port 8000) once `BACKEND_BIND` widens it: set your own
before anyone else can reach the deployment. Which keys these are, their defaults, how to generate one, what
the installer does on an existing install and what breaks when you change one
later are in
[Generated by the installer](https://docs.futureagi.com/docs/self-hosting/configuration/reference#1-generated-by-the-installer).

The gateway refuses to start when `AGENTCC_ADMIN_TOKEN` is empty, shorter
than 32 characters, a placeholder or one of the published defaults (or
contains one), the compose default included, and the app's gateway admin
endpoints refuse such a token: anyone who knows it holds the gateway's admin
API (keys, org settings, credits) and the app's copy of every org's provider
credentials. Nothing stores the token, so it can change at any time; the app
and the gateway read the same value. `./bin/install` therefore fills it on any
install, existing ones included, when it is empty or the published default,
and Standalone makes a random one on every start when it is. Without the
installer, set `AGENTCC_ADMIN_TOKEN` in `.env` to `openssl rand -hex 32` and
run `docker compose up -d`. `AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN=1` accepts a
weak token on both sides; it is for local development and the E2E stack only,
never for a host anyone else can reach.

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

**Before step 1:** If the gateway stores batches in memory rather than Redis,
pause batch submissions, finish outstanding work and collect results before
recreating the gateway. Recreation discards both the batches and their
idempotency records, even with an explicit owner. A retry can submit the work
again. Keep submissions paused until rotation is complete.

Apply each step to both the backend and the gateway. Recreate the affected
containers after each step's edits; a restart keeps the old environment.
Wait for every replica of both services to pick up the change before checking it
and moving on. Use the command for your deployment each time:

- **Root `.env` installs:** Set both tokens in the repository-root `.env` and
  run `docker compose up -d` with the install's existing Compose file selection.
- **Production overlay:** Set `AGENTCC_ADMIN_TOKEN` in `deploy/.env.production`.
  Set `AGENTCC_ADMIN_TOKEN_PREVIOUS` in the protected repository-root `.env`,
  the container environment file for both `backend` and `agentcc-gateway`.
  The overlay passes the current token from `--env-file`, not the previous one.
  At retirement, write `AGENTCC_ADMIN_TOKEN_PREVIOUS=` in the root `.env`;
  do not delete the entry. Run the production command from the repository root
  at every step:

  ```bash
  docker compose --env-file deploy/.env.production \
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

### Ports reference

All ports are configurable in `.env`. `bin/install` checks the ones the chosen
setup publishes and offers a free port when one is taken. Which ports each
setup publishes, on which interfaces, and the variable that moves each one:
[Host ports](https://docs.futureagi.com/docs/self-hosting/configuration/reference#host-ports).

To run a second copy next to an existing install, use
`./bin/install --new-instance`, or a second checkout with another
`COMPOSE_PROJECT_NAME` and other ports in its `.env`.

#### Opening the UI from another machine

The UI (3000) listens on all interfaces, the API (8000) on `127.0.0.1` only
unless `BACKEND_BIND` says otherwise, and a browser on another machine needs
three things:

1. **The API's address, reachable.** The UI calls the API at `VITE_HOST_API`,
   which defaults to `http://localhost:8000` (the port follows
   `BACKEND_PORT`): on another device, `localhost` is that device. Either put
   a reverse proxy on the host in front of `127.0.0.1:8000` (the way to serve
   it over https) and set `VITE_HOST_API` to the proxy's URL, or publish the
   API itself with `BACKEND_BIND=0.0.0.0` (or one of the host's addresses) and
   set `VITE_HOST_API=http://<host>:8000`. Then run `docker compose up -d`.
   The installer prints the exact lines for your LAN address. `BACKEND_BIND`
   opens the API to everyone who can reach that address, and it accepts any
   origin by default (see `CORS_ALLOWED_ORIGINS`).
2. **A route to object storage.** Object storage (9005) listens on `127.0.0.1`
   only, in both Compose setups (`./bin/dev --distributed` excepted), because
   its API accepts the root credentials. Every link to a stored file (dataset
   uploads and downloads, exports, audio and image previews) sends the browser
   to `MINIO_URL`, which defaults to `http://localhost:9005` and works only in
   a browser on the Docker host. Put a reverse proxy on the host in front of
   `127.0.0.1:9005`, for example a `files.example.com` virtual host with TLS
   that passes the path through unchanged (file URLs are
   `<MINIO_URL>/<bucket>/<key>`). For a single user, an SSH tunnel works too:
   `ssh -L 9005:127.0.0.1:9005 your-host`.
3. **`MINIO_URL` set to the URL the browser uses**, such as
   `https://files.example.com` (or `http://localhost:9005` with the tunnel), in
   `.env`, followed by `docker compose up -d`.

Setting `MINIO_URL` alone is not enough: the port it names must be reachable
from the browser. Publishing 9005 on all interfaces instead is possible with a
`docker-compose.override.yml`, but then anyone who can reach the port can try
the object-storage credentials, so set a strong `MINIO_ROOT_PASSWORD` first.
For a domain name, also set `BASE_URL`, `FRONTEND_URL` and `APP_URL`
([Public URLs](https://docs.futureagi.com/docs/self-hosting/configuration/reference#public-urls)). To send traces from SDKs on
other machines, put the proxy in front of the collector's `127.0.0.1:4318` the
same way and set `FI_COLLECTOR_PUBLIC_URL` to its URL: the in-app SDK snippet
and the setup screen then show it as `FI_TRACES_URL`, with `FI_BASE_URL` set to
the API's address. Omega and earlier traceAI versions read only `FI_BASE_URL`;
for them, set `FI_BASE_URL` to the `FI_TRACES_URL` address.

The `/mcp` endpoint the UI shows, MCP OAuth discovery and the host the MCP
transport accepts all use one address: `MCP_SERVER_BASE_URL` when set on the
backend, else the backend's `MCP_SERVER_HOST` Django setting, else the API's
public URL (`BASE_URL`, else `VITE_HOST_API`, else
`http://localhost:<BACKEND_PORT>`; `BASE_URL` alone on Future AGI Cloud). If
MCP is served at a different address, set `MCP_SERVER_BASE_URL` to that base
URL, without `/mcp`. For MCP OAuth sign-in from another machine, that address
must use HTTPS. HTTP is supported for sign-in only on `localhost` or
`127.0.0.1`. The consent page stays on `FRONTEND_URL`.

---

## Telemetry and outbound connections

A self-hosted install sends **deployment telemetry** to Future AGI, on by
default. When the first owner/admin account exists, it registers once with
its instance id, version and deployment type (`schema_version`,
`instance_id`, `version`, `deployment_type`, `timestamp` and
`telemetry_disabled: false`), and then sends usage counts on a schedule and
content-free journey events. The registration carries no email addresses
unless you set `FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true` in `.env`
(Helm: `config.telemetryShareAdminEmails=true`), which adds the email
addresses and email domains of its owner, admin and staff/superuser
accounts; with telemetry on and email sharing off, an install that registered with them
re-registers once without them. It never sends traces, prompts,
completions, datasets or API keys. To opt out, install with
`./bin/install --no-telemetry` (Windows: `-NoTelemetry`), or set
`FUTURE_AGI_TELEMETRY_DISABLED=true` in `.env` and run
`docker compose up -d` (Helm: `config.telemetry=false`, or `global.airgap=true`).
Opting out sends nothing to Future AGI through deployment telemetry, even if
the instance previously registered: no registration, re-registration, heartbeat,
journey event or retry. The installer shows what telemetry sends, including
whether it sends admin emails, before it asks for the first account's email.

License activation and enterprise heartbeat/check-in happen only when
`EE_LICENSE_KEY` is set to a non-whitespace value. Without a key, Falcon,
Turing and Protect requests that use Future AGI's managed AI fail locally with
`NO_ENTERPRISE_LICENSE`, and nothing is sent to Future AGI's license service or
managed gateway. Activation, check-in and managed AI egress happen only while a
license key is configured; key changes take effect after a restart. The stock Docker Compose file and the Helm chart also set
`AGENTCC_INTERNAL_API_KEY` for the bundled AgentCC gateway; other
gateway-routed model calls, including ones that name a managed model, then go
to that gateway inside your install, not to Future AGI, and succeed or fail
according to the providers configured there. Startup license validation is
local.
Licensed activation sends the instance ID, version and license-key hash;
heartbeat also requires a license ID and can be disabled with
`FUTURE_AGI_ENTERPRISE_HEARTBEAT_DISABLED=true` (Helm: `license.heartbeat=false`).
These license checks are separate from deployment telemetry; leaving the
license key unset does not disable the telemetry described above.

Every other outside service (HubSpot, Slack, Mixpanel, PostHog, reCAPTCHA,
Sentry, Mailgun) stays off until you give it a key. Users' browsers load the
UI's fonts, icons and a few other assets from public hosts. The code editor
(Monaco) is one of them: the browser loads it from `cdn.jsdelivr.net`, so where
browsers cannot reach that host, the code editors (custom eval code, the AI
Providers configure dialog for Azure and Vertex AI, JSON fields) stay on
"Loading...". The AI provider logos come from a public S3 bucket and show as
broken images without it.

[Telemetry and outbound connections](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry) is the reference: the exact payloads
and schedule while telemetry is on, how to see what your install sent, and
every other outbound connection, with what an install that allows no
outbound traffic must also set.

---

## Services and what they do

Image by image (ports, users, health checks, sizes): [Container images](https://docs.futureagi.com/docs/self-hosting/images).

Not in either stack: the Omega gateway (`/omega/api`), which you need only to
use Omega EE through this install. The Helm chart runs it with
`omega.enabled`; with Compose you start it yourself, see
[Omega gateway (optional)](#omega-gateway-optional).

### Standalone

| Service         | Purpose                                                                                                                                                                                                                                                                                                                              |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `app`           | Everything except the databases and `code-executor`, under one process supervisor: the Django API with its Temporal worker, the Temporal dev server (SQLite in the `app-data` volume), Redis (in memory), object storage (in `app-data`), the fi-collector trace collector, the agentcc-gateway LLM proxy, and nginx serving the UI. |
| `postgres`      | Primary transactional store (users, traces, datasets, evals, prompts, annotations).                                                                                                                                                                                                                                                  |
| `clickhouse`    | Analytics store for traces, spans, dashboards and evaluation queries. Fed from Postgres by an in-process outbox.                                                                                                                                                                                                                     |
| `serving`       | `ml` profile only. Embeddings and small-model inference.                                                                                                                                                                                                                                                                             |
| `code-executor` | nsjail sandbox for Python and JavaScript code evals; the app sends every code eval to it. Not privileged; runs under the `fa-code-executor` seccomp and AppArmor profiles (the host loads the AppArmor one) and needs unprivileged user namespaces.                                                                                  |

Standalone gives the LLM gateway its own Redis in the `app` container, `127.0.0.1:6380`, database 4 (`AGENTCC_REDIS_*`), for its run guards, budgets, rate limits, key revocations and credit outbox, and `REDIS_URL` uses the same instance and database. Django's cache, locks and channels keep the other, evicting Redis (`127.0.0.1:6379`, databases 1 to 3, capped by `REDIS_MAXMEMORY`), which nothing needs after a restart. The gateway's Redis is durable and never evicts: it keeps an append-only file in the `app-data` volume (`/data/gateway-redis`), fsynced every second, so a Redis or `app` restart keeps budgets and run state, losing at most about one second of writes (as a crash would); it is backed up and restored with that volume. It is capped by `GATEWAY_REDIS_MAXMEMORY` (default `256mb`: the request-log spool's 64 MiB plus about 1 KB per run and 250 bytes per tool call over a day, with headroom). When it is full, Redis refuses writes and the gateway refuses the calls whose state it cannot store (`budget_state_unavailable` for a run with a run budget, `policy_unavailable` for a run-guarded tool call), never silently allowing them past a budget; raise the cap and run `docker compose up -d`. An install upgraded from an earlier version starts this Redis empty: the earlier one kept nothing across the restart an upgrade makes, org budgets are counted again from recorded spend when the gateway starts, and revoked keys stay refused (their status is in Postgres). The gateway waits up to 2 minutes for the API to answer before it starts, and until it has read the recorded spend, a call held to an org budget that blocks is refused `503 budget_state_unavailable` ("cannot be checked right now. Retry shortly.") instead of being counted from zero; it keeps retrying until the API answers. An org that sets `budgets.fail_mode=open` is not held.

### Distributed

| Service                                                  | Purpose                                                                                                                                                                                                                                                                                                                                                                                    |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `frontend`                                               | The React app served by nginx.                                                                                                                                                                                                                                                                                                                                                             |
| `backend`                                                | Django API: REST, gRPC and WebSockets. Reads and writes Postgres, ClickHouse, Redis and MinIO.                                                                                                                                                                                                                                                                                             |
| `worker`                                                 | Temporal worker polling every queue except the exact-aggregation queue and those in `TEMPORAL_EXCLUDED_QUEUES` (default: the simulation runner's). With the `all` or `workers` profile, per-queue workers (`worker-default`, `worker-tasks-s`, `-l`, `-xl`, `worker-trace-ingestion`, `worker-agent-compass`, `worker-simulation-runner`) join it.                                         |
| `worker-exact-aggregation`                               | Single-slot worker for exact analytics, the admission boundary for expensive queries.                                                                                                                                                                                                                                                                                                      |
| `agentcc-gateway`                                        | Go LLM proxy. Routes calls to OpenAI, Anthropic, Gemini, Bedrock, Vertex and others; retries, rate limits, logging.                                                                                                                                                                                                                                                                        |
| `serving`                                                | Embeddings and small-model inference.                                                                                                                                                                                                                                                                                                                                                      |
| `code-executor`                                          | nsjail sandbox for code evals. Not privileged; runs under the `fa-code-executor` seccomp and AppArmor profiles (the host loads the AppArmor one) and needs unprivileged user namespaces.                                                                                                                                                                                                   |
| `fi-collector`                                           | OTLP receiver: writes spans to ClickHouse.                                                                                                                                                                                                                                                                                                                                                 |
| `property-catalog-kafka`, `fi-property-catalog-consumer` | The observed-attribute catalog: the collector publishes span attributes to Kafka, the consumer indexes them for filter suggestions.                                                                                                                                                                                                                                                        |
| `postgres`                                               | Primary transactional store.                                                                                                                                                                                                                                                                                                                                                               |
| `clickhouse`                                             | Analytics store for traces, spans, dashboards and evaluation queries.                                                                                                                                                                                                                                                                                                                      |
| `redis`                                                  | Cache, rate limits, locks and live updates (the channel layer). Also the invalidation bus between the backend and fi-collector: the backend (`REDIS_URL`) and fi-collector (`FI_AUTH_REDIS_ADDR`) must point at the **same** Redis. A mismatch is a silent failure: key revocation and project-delete cache invalidation stop working, and the collector's auth cache only expires by TTL. |
| `minio`                                                  | S3-compatible object storage (uploaded files, eval artifacts). The backend reaches it at `S3_ENDPOINT_URL` (a Docker host name); links returned to the browser use `MINIO_URL` (default `http://localhost:9005`). See [Opening the UI from another machine](#opening-the-ui-from-another-machine).                                                                                         |
| `temporal`                                               | Durable workflow server. Shares the main Postgres.                                                                                                                                                                                                                                                                                                                                         |
| `peerdb-*` (7 containers)                                | Postgres → ClickHouse change data capture.                                                                                                                                                                                                                                                                                                                                                 |

The one-shot jobs (`postgres-schema-bootstrap`, `clickhouse-native-bootstrap`,
`clickhouse-cdc-bootstrap`, `metrics-schema-bootstrap`, `peerdb-temporal-init`,
`peerdb-init` and four for the catalog) set up the schema, the mirrors and the
catalog, then exit. `metrics-schema-bootstrap` changes nothing unless
`METRICS_ENABLED=1` is set in `.env`.

---

## Omega gateway (optional)

The Omega gateway (`services/omega-gateway`, not the agentcc LLM gateway on
port 8090) is the one door from this install to Omega EE, Future AGI's
separate agent platform: the UI's Omega pages and programs with a personal API
key call `/omega/api/...` on the UI's origin, and the gateway checks the
caller, forwards only the routes in its route manifest to Omega EE, and
refuses the rest.

**No Compose install starts it.** Standalone, Distributed and the production
Compose overlay have no gateway container; on Kubernetes the Helm chart runs it
only with `omega.enabled`. Without a gateway, the UI's nginx answers
`GET /omega/api/healthz` with `{"live":false}` and the rest of `/omega/` with
`404`. With `VITE_OMEGA_CONSOLE` unset, the UI shows its **Agent
infrastructure** (Omega) group only when that probe answers `{"live":true}`;
`1` or `true` shows it without asking, `0` or `false` hides it. Nothing else
in Future AGI needs the gateway.

**When you need it.** Only when you run Omega EE (a separate deployment, not
in this repository) and want to use it through this install. The whole path is:

1. **Omega EE**, reachable from the gateway, trusting your issuer URL and the
   public key from step 2.
2. **A signing key pair.** The backend signs short-lived keys with the
   private half; the gateway and Omega EE check them with the public half:

   ```bash
   openssl genrsa -out ~/omega-issuer.pem 2048 && chmod 600 ~/omega-issuer.pem
   node -e 'const c=require("node:crypto"),fs=require("node:fs");const k=c.createPublicKey(fs.readFileSync(process.argv[1]));fs.writeFileSync(process.argv[2],JSON.stringify({keys:[{...k.export({format:"jwk"}),kid:process.argv[3],alg:"RS256",use:"sig"}]})+"\n")' ~/omega-issuer.pem ~/omega-issuer.jwks.json omega-1
   ```

   `omega-1` is the key id (`kid`); `~/omega-issuer.jwks.json` holds the
   public key only.

3. **The backend's session exchange**, which is off (`503`) until the API
   process has `OMEGA_SQUAD_DELEGATION_ISSUER` (your https issuer URL),
   `OMEGA_SQUAD_DELEGATION_KEY_ID` (`omega-1`) and
   `OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE` (the PEM's absolute path inside
   the container, owned by the user the API runs as, mode `0400` or `0600`;
   all rules in [Session exchange](services/omega-gateway/README.md#session-exchange-django)).
   The Compose files have no setting for these yet: add them, and the PEM as a
   read-only mount, to `app` (Standalone) or `backend` (Distributed) in a
   `docker-compose.override.yml`, then `docker compose up -d`. The Helm chart
   sets them from `omega.issuer`.
4. **Products admitted.** Self-hosted installs admit new organizations to all
   five Omega products (`console`, `sandboxes`, `deployments`, `studio_tab`,
   `hub`) by default during bootstrap and first-owner creation (opt out with
   `OMEGA_SELFHOST_DEFAULT_ADMIT=false`). To customize admission per
   organization, create a staff/superuser operator with
   `manage.py create_user --staff --superuser` (no raw SQL or `manage.py shell`
   required), then grant rollout operator access and run
   `manage.py omega_rollout` with an explicit `--reason`:

   ```bash
   # Bootstrap a staff/superuser operator (omit --password to be prompted):
   docker compose exec app python manage.py create_user \
     --email <superuser@example.com> --name "Platform Admin" --staff --superuser

   docker compose exec -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator \
     -e NO_STARTUP_DB_MUTATIONS=false app python manage.py omega_rollout \
     grant-operator --email <operator@example.com> --by <superuser@example.com> --reason "initial setup"
   docker compose exec -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator \
     -e NO_STARTUP_DB_MUTATIONS=false app python manage.py omega_rollout \
     allow studio_tab --org <org-uuid> --cohort staff --actor <operator@example.com> --reason "enable studio"
   ```

   A workspace explicitly denied or opted out gets `404 product_not_admitted`.
5. **Host-events shared secret and route policy.** The gateway fetches Omega EE's
   live route manifest from `GET /host/console-route-manifest` (signed with
   `OMEGA_HOST_EVENTS_SECRETS_FILE`) and applies the route policy named by
   `OMEGA_GATEWAY_ROUTE_POLICY_FILE`. Generate the `0600` shared secret file
   once and mount or share it with **both** Omega Gateway and Omega EE:

   ```bash
   ./services/omega-gateway/scripts/init-selfhost.sh ~/omega-host-events-secrets.json
   ```

   Point `OMEGA_GATEWAY_ROUTE_POLICY_FILE` at the default self-host policy
   `services/omega-gateway/config/selfhost-route-policy.json` (which maps each
   Omega EE route family explicitly to its product with no catch-all rule).
6. **The gateway and Console assets**, started below (or via the optional
   Compose stack `services/omega-gateway/docker-compose.selfhost.yml`), and a
   **proxy route** (or separate Console origin via `VITE_OMEGA_CONSOLE_URL`)
   serving `/omega/console/`, `/omega/api/`, and `/ws/`.

**Start it on one machine (local mode).** It needs Node.js 22 or newer and has
no npm dependencies, so there is nothing else to install. Local mode accepts
loopback URLs only and listens on `127.0.0.1` only. From the root of the
checkout:

```bash
node --version                     # v22.0.0 or newer
./services/omega-gateway/scripts/init-selfhost.sh ~/omega-host-events-secrets.json
cp services/omega-gateway/config/local.env.example ~/omega-gateway.env
# edit ~/omega-gateway.env (table below), then:
node --env-file="$HOME/omega-gateway.env" services/omega-gateway/src/server.mjs
```

The copy lives outside the checkout; the template holds no credential. Set
these lines in it:

| Variable                           | Set it to                                                                                                                                                                                                                                    |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `OMEGA_REMOTE_BASE_URL`            | Omega EE's loopback URL (default self-host port `http://127.0.0.1:8787`; note `4318` is Future AGI's trace collector, not Omega EE).                                                                                                         |
| `OMEGA_SESSION_EXCHANGE_URL`       | `http://127.0.0.1:8000/accounts/omega/session-exchange/` as in the template, with your `BACKEND_PORT` if it is not 8000.                                                                                                                     |
| `OMEGA_ASSERTION_JWKS_FILE`        | Uncomment it and give the absolute path of `~/omega-issuer.jwks.json`. Without it the gateway starts and its probes pass, but every signed-in Omega request is refused `503 verification_unavailable`.                                       |
| `OMEGA_GATEWAY_ROUTE_POLICY_FILE`  | `services/omega-gateway/config/selfhost-route-policy.json` (or your deployment-specific `omega-gateway-route-policy/v1` JSON file). Without it every Console route fails closed (`403 route_not_in_manifest`).                                |
| `OMEGA_HOST_EVENTS_SECRETS_FILE`   | Absolute path to the `0600` `omega-host-events-secrets/v1` JSON file generated by `init-selfhost.sh` and shared with Omega EE. Without it the gateway cannot load EE's route manifest and every Console route returns `403`.                 |
| `OMEGA_GATEWAY_HOST_EVENTS_KEY_ID` | Key id inside `OMEGA_HOST_EVENTS_SECRETS_FILE` (default `selfhost-1`).                                                                                                                                                                       |
| `OMEGA_CONSOLE_ORIGIN`             | Optional separate-origin Console listener URL (e.g. `http://127.0.0.1:8089` locally, or `https://console.example.com` in production). Pair with `OMEGA_CONSOLE_PORT=8089`, `OMEGA_CONSOLE_STATIC_DIR`, and `VITE_OMEGA_CONSOLE_URL`.          |
| `OMEGA_CONSOLE_STATIC_DIR`         | Absolute path to the built Omega EE Console static bundle (`packages/console/dist` or the packaged `edge-console` output) served by the Console-origin listener.                                                                             |
| `PORT`                             | The gateway's port: `8088` in the template. Do not leave it unset: the default, `8080`, is the model server's port (`SERVING_PORT`) in Distributed.                                                                                          |

Confirm the gateway has both a healthy dependency probe **and** a loaded route
manifest (`"event":"omega-gateway.route-manifest","status":"loaded"` in gateway
stdout — `/readyz` alone checks dependencies, not route admission).

> **Omega SDK / CLI base URLs:** Omega OSS Studio endpoints (`/studio/v1/...`)
> are served by your local `omega dev` / Studio daemon, while workspace Console,
> Fleet, Sandboxes, and Deployments endpoints (`/workspace/...`) are served
> through this gateway at `http://localhost:3080/omega/api` (not directly on the
> EE daemon's `/studio/v1`).

An exported shell variable wins over the file, so `unset PORT` (or the other
name) if one is set. It is up when it prints
`{"event":"omega-gateway.listening","listener":"app","url":"http://127.0.0.1:8088","mode":"local","rateStore":"memory","otlp":false}`.
Check it from another terminal:

```bash
curl -sS -w ' %{http_code}\n' http://127.0.0.1:8088/healthz   # {"live":true} 200: the gateway runs
curl -sS -w ' %{http_code}\n' http://127.0.0.1:8088/readyz    # {"ready":true,...} 200: Omega EE and the session exchange answer
```

Until both answer, `/readyz` is `503` and names the check that failed, for
example `{"ready":false,"checks":{"ee":"fail","exchange":"ok"},"requestId":"..."}`:

- `ee`: Omega EE did not answer `GET <OMEGA_REMOTE_BASE_URL>/readyz` with
  `200`, `Content-Type: application/json` and `{"status":"ready","ready":true}`
  (no redirects). Run `curl -sS -i <OMEGA_REMOTE_BASE_URL>/readyz` to see what
  it answers.
- `exchange`: `OMEGA_SESSION_EXCHANGE_URL` did not answer `401` to an
  unauthenticated `GET`: the API is down or the URL is wrong
  (`curl -sS -o /dev/null -w '%{http_code}\n' <OMEGA_SESSION_EXCHANGE_URL>`
  prints `401` when it is right). `ok` proves the URL only, not step 3: a
  signed-in request still gets `503 omega_issuer_unavailable` while the
  exchange is off.

The gateway keeps each answer for 2 seconds only, so once a dependency
recovers `/readyz` turns `200` without a restart. After editing the file, stop the
gateway (`Ctrl-C`; it logs `omega-gateway.stopped` and exits 0) and start it
again.

If it does not start:

| You see                                                                            | Do this                                                                                                                                                         |
| ---------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Error: OMEGA_SESSION_EXCHANGE_URL is required for tenant-bound sessions` (exit 1) | The variable is missing or blank: start with `--env-file` as above and check the line in the file. Any other `Error: OMEGA_...` line names the variable to fix. |
| `node: /home/you/omega-gateway.env: not found` (exit 9)                            | The `--env-file` path is wrong: `ls -l ~/omega-gateway.env`.                                                                                                    |
| `Error: listen EADDRINUSE: address already in use 127.0.0.1:8088` (exit 1)         | Another process holds the port (`ss -ltnp 'sport = :8088'` names it). Stop it, or set `PORT` to a free port and use that port in the checks and the proxy.      |

**Point the UI at it (Embedded Console + API + WebSockets).** The UI frames
the embedded Console from `VITE_OMEGA_CONSOLE_URL` (default
`/omega/console/?embed=1`) and sends Omega API requests to `/omega/api/*` on
its own origin. Because the UI's own nginx answers `/omega/` with `404` when no
edge proxy is in front, choose one of two supported setups:

1. **Recommended for production (separate Console origin):** Enable the
   gateway's Console-origin listener (`OMEGA_CONSOLE_ORIGIN=https://console.example.com`,
   `OMEGA_CONSOLE_PORT=8089`, `OMEGA_CONSOLE_STATIC_DIR=/srv/omega-console`
   holding the packaged EE `edge-console` build) and set
   `VITE_OMEGA_CONSOLE_URL=https://console.example.com/?embed=1` in Future AGI's
   `.env` (on Kubernetes, the Helm chart sets `VITE_OMEGA_CONSOLE_URL`
   automatically when `omega.gateway.console.enabled=true`). Separate origins
   keep Console scripts isolated from Future AGI's browser storage.
2. **Same-origin self-host reverse proxy (nginx or Caddy):** Start the
   gateway's Console listener on `127.0.0.1:8089` (serving
   `OMEGA_CONSOLE_STATIC_DIR`) and proxy `/omega/console/`, `/omega/api/`,
   `/ws/`, and `/` through nginx (`services/omega-gateway/config/nginx.conf.example`)
   or Caddy:

   **nginx** (full copy in `services/omega-gateway/config/nginx.conf.example`):

   ```nginx
   location /omega/console/ {
       proxy_pass http://127.0.0.1:8089/;
       proxy_http_version 1.1;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
   }
   location /omega/api/ {
       access_log /var/log/nginx/omega-api.log omega_no_query;
       proxy_pass http://127.0.0.1:8088;
       proxy_http_version 1.1;
       proxy_buffering off;
       proxy_read_timeout 3600s;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_set_header Connection "";
   }
   location /ws/ {
       proxy_pass http://127.0.0.1:8000;
       proxy_http_version 1.1;
       proxy_read_timeout 3600s;
       proxy_set_header Host $host;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection $connection_upgrade;
   }
   location / {
       proxy_pass http://127.0.0.1:3000;
       proxy_http_version 1.1;
       proxy_set_header Host $host;
   }
   ```

   **Caddy** (`Caddyfile`, `caddy run --config Caddyfile`):

   ```
   http://localhost:3080 {
   	bind 127.0.0.1
   	handle_path /omega/console/* {
   		reverse_proxy 127.0.0.1:8089
   	}
   	handle /omega/api/* {
   		reverse_proxy 127.0.0.1:8088 {
   			flush_interval -1
   		}
   	}
   	handle /ws/* {
   		reverse_proxy 127.0.0.1:8000
   	}
   	handle {
   		reverse_proxy 127.0.0.1:3000
   	}
   }
   ```

`curl -sS http://localhost:3080/omega/api/healthz` then answers
`{"live":true}` (the UI's own port answers `{"live":false}`), and
`curl -sSI http://localhost:3080/omega/console/` answers `200`. Open, or
reload, the UI at `http://localhost:3080`: it asks once per page load.
`flush_interval -1` (and `proxy_buffering off` in nginx) keeps event streams
unbuffered.

You can also run the gateway in Docker via the optional Compose stack
`services/omega-gateway/docker-compose.selfhost.yml` (mounts the default route
policy, host-events secret, JWKS, and Console static directory).

### Deployments engine (Omega EE `selfhost` / `deploy-host` profile)

When Omega EE runs with host assertions enabled, project deployments refuse to
run on the control-plane host's own Docker engine (`503 deployments_unavailable`)
unless a dedicated deployment engine is configured. Do **not** bind the
control-plane host's Docker socket as a workaround.

Provision Omega EE using its supported `selfhost` (or `deploy-host`) profile on
a dedicated deploy-engine host, which brings up the isolated mTLS DinD engine
and egress firewall helper:

1. Follow Omega EE's `deploy/selfhost/README.md` and explicitly opt into the
   Deployments preview with `OMEGA_DEPLOYMENTS_PREVIEW=accept`:

   ```bash
   sudo env OMEGA_DEPLOYMENTS_PREVIEW=accept sh deploy/selfhost/install.sh <channel> <release>
   ```

   (Or invoke `OMEGA_DEPLOYMENTS_PREVIEW=accept OMEGA_RELEASE_PROFILE=selfhost sh deploy/release-compose.sh ...`.)
2. Verify end-to-end project deployments with Omega EE's included acceptance
   script (`deploy/selfhost/verify/deployment.sh`).
3. Confirm Omega EE has `OMEGA_WORKSPACE_DEPLOY_ENGINE_ADDRESS`,
   `OMEGA_WORKSPACE_DEPLOY_ENGINE_PORT_RANGE`, and
   `OMEGA_WORKSPACE_DEPLOY_ENGINE_DOCKER_HOST` configured from the `selfhost`
   profile, then reload the Future AGI **Deployments** page.

**For a server other people use**, local mode is wrong: it binds `127.0.0.1`
and accepts only loopback URLs. Start from an empty file, not the template,
with `OMEGA_GATEWAY_MODE` unset (cloud, the default) and
`OMEGA_GATEWAY_BASE_PATH=/omega/api`, Omega EE and the session exchange on
HTTPS URLs that are not loopback, `OMEGA_ASSERTION_JWKS_FILE`, and
`OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL` ([Modes](services/omega-gateway/README.md#modes)).
Cloud mode listens on `0.0.0.0` (or `HOST`): keep the port closed to
everything but your proxy, and make the proxy log no query strings on
`/omega/api` (terminal channel tokens travel in the URL; see
[Channel routes](services/omega-gateway/README.md#channel-routes-the-conversations-computer)).
On Kubernetes the chart does all of this with `omega.enabled` (the `omega.*`
rows in the [chart's values](deploy/helm/futureagi/README.md#values)); no
gateway image is published with the chart's version, so build and push one
from `services/omega-gateway/Dockerfile` and set `omega.gateway.image.tag`.

Everything else (the request path, error codes, rate limits, the
Console-origin listener, logs and shutdown):
[services/omega-gateway/README.md](services/omega-gateway/README.md).

### Embedded Console signer key (Enterprise / Omega Console)

To let the embedded Console call models through AI Gateway (`POST /agentcc/console-run/authorizations/`), register the Omega Enterprise agent service's Ed25519 public key in Future AGI. Without a registered signer key, that endpoint returns `409 console_run_not_configured` (fail-closed by design).

1. Generate an Ed25519 key pair on the Omega Enterprise agent service host (keep the private key secret; export the raw 32-byte public key as unpadded base64url, 43 characters):

```bash
python3 - <<'PY'
import base64
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

priv = Ed25519PrivateKey.generate()
pub = priv.public_key().public_bytes(
    serialization.Encoding.Raw, serialization.PublicFormat.Raw
)
print("PUBLIC_KEY_B64URL=", base64.urlsafe_b64encode(pub).rstrip(b"=").decode())
print(
    priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
)
PY
```

2. Configure the Omega Enterprise agent service with the private key and Future
   AGI origins:

   | Omega EE variable                    | Set it to                                                                    |
   | ------------------------------------ | ---------------------------------------------------------------------------- |
   | `OMEGA_CONSOLE_RUN_SIGNER_KEY_PATH`  | Absolute path to the Ed25519 PKCS#8 PEM private key (`0600`) on Omega EE.    |
   | `OMEGA_CONSOLE_RUN_SIGNER_KID`       | Key id matching `--kid` below (e.g. `k1`).                                   |
   | `OMEGA_EE_DEPLOYMENT_ID`             | Deployment id matching `--deployment` below (e.g. `selfhost-1`).             |
   | `OMEGA_FA_API_ORIGIN`                | Future AGI backend origin reachable from EE (e.g. `http://127.0.0.1:8000`).  |
   | `OMEGA_FA_GATEWAY_ORIGIN`            | Future AGI AgentCC gateway origin reachable from EE (e.g. `http://127.0.0.1:8090`). |

3. Register the matching public key on Future AGI. Because running containers
   keep `NO_STARTUP_DB_MUTATIONS=true`, pass the explicit operator flags (and
   use `manage.py` in the container's working directory; `--public-key-file`
   also accepts an Ed25519 SPKI PEM file from `openssl pkey -pubout`):

```bash
docker compose exec \
  -e SERVICE_TYPE=bootstrap \
  -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false \
  app python manage.py agentcc_console_run_signer_keys \
  --add --deployment selfhost-1 --kid k1 \
  --public-key="<PUBLIC_KEY_B64URL>" \
  --operator "<your-name>"
```

List active and revoked keys (read-only; runs without operator flags):

```bash
docker compose exec app python manage.py agentcc_console_run_signer_keys
```

Rotate or revoke a key (at most two active keys per deployment):

```bash
docker compose exec \
  -e SERVICE_TYPE=bootstrap \
  -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false \
  app python manage.py agentcc_console_run_signer_keys \
  --revoke --kid k1 --operator "<your-name>"
```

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

### Gateway video job state

Video generation is off by default. Before enabling it, configure the gateway's
Redis with AOF (`appendfsync everysec`) or RDB snapshots and
`maxmemory-policy noeviction` so job state survives restarts and memory pressure
does not evict it. The gateway logs a warning when it can read a policy other
than `noeviction`; managed Redis may deny that check. The default Standalone
in-memory Redis is insufficient for durable video state. See the
[video configuration](agentcc-gateway/docs/video-generation/configuration.md).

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

## Webhooks to private destinations

A self-hosted install refuses to send webhooks to private or intranet
addresses unless the operator allows them. Three settings in the app backend's
environment allow chosen private destinations. A hosted install ignores all
three. Each takes a comma-separated list; spaces around entries are ignored.

| Setting                             | Format                                             | What it allows                                                                                                                                              |
| ----------------------------------- | -------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `FI_WEBHOOKS_PRIVATE_CIDRS`         | IPv4 or IPv6 networks in CIDR notation             | A private address inside one of these networks can receive webhooks. Private addresses outside them stay refused.                                           |
| `FI_WEBHOOKS_PRIVATE_PORTS`         | Port numbers; `443` when unset                     | The ports an allowed private address can be reached on. Public addresses are not affected.                                                                  |
| `FI_WEBHOOKS_ALLOWED_PRIVATE_HOSTS` | Host names, matched exactly and case-insensitively | These internal host names pass the host-name checks, such as a name with no public suffix. The addresses they resolve to still need the two settings above. |

For example, with placeholder values:

```bash
FI_WEBHOOKS_PRIVATE_CIDRS=10.20.0.0/16,fd00:1234::/48
FI_WEBHOOKS_PRIVATE_PORTS=443,8443
FI_WEBHOOKS_ALLOWED_PRIVATE_HOSTS=hooks.internal.example
```

Set them where the backend reads its environment and restart it.

**Safety.** List only networks, ports and host names you control and intend
to receive webhooks, and keep each list as narrow as you can. Some addresses stay refused
whatever these settings say: loopback (`127.0.0.0/8`, `::1`), link-local,
multicast, unspecified and cloud metadata addresses, and the host names
`localhost` and `*.localhost` and the cloud metadata host names. An address
that embeds an IPv4 address (for example a NAT64 or 6to4 address) is allowed
only when that IPv4 address is public or inside an IPv4 network you listed.

**HTTPS.** Webhook URLs must use `https`. These three settings do not change
that. On a self-hosted install the operator can separately allow `http` with
`FI_WEBHOOKS_ALLOW_HTTP=true`; a plain-`http` URL to a private address then also
needs its port (80 when the URL names none) in `FI_WEBHOOKS_PRIVATE_PORTS`.
Use `https` where you can: with `FI_WEBHOOKS_ALLOW_HTTP` on, payloads to `http`
URLs are sent unencrypted.

---

## Upgrading

**Upgrading from 1.58.** Budgets you saved in 1.58 are enforced after the
upgrade, even if you never turned on the Org config budgets switch. Before
you upgrade, review **Gateway > Budgets** and raise or remove any limit you
don't want enforced.

For installs **not enrolled in automatic updates**, the manual installer path is:

```bash
git pull
./bin/install            # add --from-source if you run a branch from source
```

Re-running the installer adds new keys from `.env.example`, stays on the
setup `.env` records, pulls the images `.env` selects and waits for the stack
to be ready. Migrations run automatically on start. An install that follows
`:latest` (empty version keys) gets the new release this way (the code
executor gets the digest the new compose files pin); one whose
version keys are set, by you or by `./bin/update`, keeps running those
versions until you change the keys (or use `./bin/update`, below).

Generated secrets are kept. On an existing install, an unset, empty or
published-default `FI_API_SECRET_PEPPER` is rotated: the installer generates
a new pepper and adds the published default to `FI_API_SECRET_PEPPERS_RETIRED`,
deduplicated in existing order. Operator-set peppers are never changed. Both
the API and collector receive the retired list, so keys sealed under the
default still authenticate. Keep that retired value until
`manage.py api_secrets status` shows `hashed_under_retired_pepper: 0`.
`bin/install.ps1` follows the same rules.

On Helm, [prepare the verified chart](deploy/helm/futureagi/UPGRADING.md#prepare-a-signed-release-without-changing-the-cluster).
**From 1.59 or earlier to this release**, [stop the old writers and take the backup with its key](deploy/helm/futureagi/UPGRADING.md#stop-the-old-writers-before-upgrading)
before running the [Direct Helm upgrade](deploy/helm/futureagi/UPGRADING.md#direct-helm) with your context, namespace and current values.

**Automatic updates (Standalone, opt-in).** A Standalone install can opt in once to
updates that run by themselves, migrations included, with a cold backup and an
automatic restore if the new version fails. An install that opted in should not
be upgraded with `git pull` and `./bin/install`: that stops its automatic updates.
If you need manual changes, first complete the
[safe handoff to manual operations](deploy/update/README.md#safe-handoff-to-manual-operations).
See [Automatic updates](#automatic-updates-opt-in) below.

**Signed updates with rollback.** `./bin/update` applies a signed release to
a Docker Compose install. It backs up first and verifies the managed Future AGI
images' digests against the release's Sigstore-signed manifest. Other service
images are outside that digest check. It waits for the stack the way
`./bin/install` does and can roll the update back. It changes only the managed
image-version keys in `.env`:

```bash
git fetch --tags && git checkout vX.Y.Z   # the release's compose files
./bin/install --no-up -y                  # only if the release adds settings
./bin/update check                        # what would happen; changes nothing
./bin/update apply
```

The first update pins the version keys of an install that followed `:latest`;
keep upgrading it with `./bin/update`. See
[`deploy/update/README.md`](deploy/update/README.md) for the backup hook,
production installs (a two-step update around the release's initialization
jobs), rollback and exit codes.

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

**Simulation environment versioning.** `HARNESS_VERSIONING_ENABLED` is on
by default. Explicit `false` disables versioning for new environments;
existing versions are retained. There is no manual-backfill prerequisite
before upgrading.

When the corresponding installer/update/Helm hookup ships, `bin/install`,
`bin/install.ps1` and a manual `bin/update apply` start
`harness_versions_backfill --auto` after the app is ready. Non-hosted Helm
installs and upgrades start it after schema bootstrap. Scheduled automatic
apply does not invoke it. Starting is not completion: `off` and
`already_running` are distinct from `complete`. A failed backfill warns and
can be retried.

If progress shows `not_started`, or a previous attempt needs retrying, use
the operator command below (in Standalone, use `app` instead of `backend`):

```bash
docker compose exec backend python manage.py harness_versions_backfill --check
docker compose exec -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py harness_versions_backfill --auto
```

`--check` changes nothing and lists what the backfill would do; address its
errors before a manual retry. The backfill writes to the database, so it
runs as a one-off operator process: the three variables apply to that
process only, and running services keep `NO_STARTUP_DB_MUTATIONS=true`.

On Helm: `kubectl -n futureagi exec deploy/futureagi-backend -c backend -- python manage.py harness_versions_backfill --check`, then `kubectl -n futureagi exec deploy/futureagi-backend -c backend -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false python manage.py harness_versions_backfill --auto`.

The backfill is safe to run again later, for example for environments that
were busy the first time. It respects an explicit versioning-off setting.
See the [configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)
for the two flags that follow it.

**Refreshing the demo dataset.** An organization created on an earlier
release keeps the demo dataset that release seeded.
`replace_unedited_demo_rows` rewrites the rows of that dataset that nobody
has changed with the rows the seed writes now. Rows anyone edited or added
are left as they are, and so is every other dataset. Run the dry run first:
it changes nothing and locks no row, so it runs in the running service as it
is (in Standalone, use `app` in place of `backend`):

```bash
docker compose exec backend python manage.py replace_unedited_demo_rows --dry-run
docker compose exec -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py replace_unedited_demo_rows
```

Each run prints six counts: organizations touched, rows replaced (rows that
would be replaced, on the dry run), rows left because edited, rows left
because added after the seed, rows left because the dataset's seeded columns
changed, and organizations failed. The real run writes to the database, so it
runs as a one-off operator process: the three variables apply to that process
only, and the running services keep `NO_STARTUP_DB_MUTATIONS=true`. Each
organization is changed in its own transaction. One that fails is left
unchanged and counted, the others are done, and the command exits with an
error; run it again to retry. Once a run has finished cleanly, running it
again changes nothing.

On Helm: `kubectl -n futureagi exec deploy/futureagi-backend -c backend -- python manage.py replace_unedited_demo_rows --dry-run`, then `kubectl -n futureagi exec deploy/futureagi-backend -c backend -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false python manage.py replace_unedited_demo_rows`.

**Pinning versions.** In Standalone, `FUTURE_AGI_VERSION` tags the app image
and `CODE_EXECUTOR_VERSION` the code executor.
In Distributed each image is versioned on its own: `FUTURE_AGI_VERSION` for
the backend and workers, `FRONTEND_VERSION`, `AGENTCC_GATEWAY_VERSION`,
`FI_COLLECTOR_VERSION`, `SERVING_VERSION`, `CODE_EXECUTOR_VERSION`. An empty
`CODE_EXECUTOR_VERSION` does not mean `latest`: it runs the digest the
release's compose files pin (see [Code executor image pin](#code-executor-image-pin)).
Bump the variable(s) in `.env`, then:

```bash
docker compose pull
docker compose up -d
```

Downtime is about the time the app (or backend) takes to restart. To roll
back, set the bumped variable(s) to the previous tag and re-run the same two
commands. To pin an exact image digest, use a `docker-compose.override.yml`,
never `FUTURE_AGI_VERSION`; see [Verifying an image](https://docs.futureagi.com/docs/self-hosting/images#verifying-an-image).

### Code executor image pin

When `CODE_EXECUTOR_VERSION` is empty or unset, `docker-compose.yml` and
`docker-compose.distributed.yml` do not run the code executor by tag. They
run it by digest: `futureagi/code-executor:v1.59.1@sha256:cde9948a…f257`.
The pin record, `deploy/code-executor-image.json`, holds:

- the image, its version and its index digest;
- the source revision it was built from (its
  `org.opencontainers.image.revision` label);
- the digest of each platform's manifest.

The compose defaults must name the same version and digest.

`scripts/verify-code-executor-pin.py` checks the pin against the image:

```bash
# Docker Hub, anonymously
python3 -I scripts/verify-code-executor-pin.py --source registry \
  --compose docker-compose.yml docker-compose.distributed.yml
# the image already pulled on this host
python3 -I scripts/verify-code-executor-pin.py --source local
```

- **`--source registry`** fetches the image index by its digest. It checks
  that every manifest and blob it reads hashes to the digest it asked for, and
  that the platforms match the record. It also checks that every platform's
  image carries the recorded revision label, and the version label when the
  image has one.
- **`--source local`** runs `docker image inspect` on the pinned reference.
  The image's repo digests must include it, and its revision label must
  match.
- **`--compose`** also checks that the default in each named file equals the
  pin.
- **`--pin FILE`** checks another record.

It prints one `OK` line and exits 0, or prints one line per problem and exits 1.

**The current pin predates this source tree.** It names v1.59.1, built from
revision `1cca6b23710ca1a2b7aeae1fe974556173c4a71c`. That commit is not in
this repository's history, and that image does not contain the executor
changes made since then: it has no `executor-init`, no API token check and no
per-run `egress_guard` filter, and it ignores `network: "none"` and
`require_sandbox`. It is the build `:latest` resolved to before the pin. The
pin fixes the default to one known, verifiable build. It does not make that
build current: refresh it before relying on the executor protections this
guide describes.

**Refreshing the pin for a release:**

1. Build and push `futureagi/code-executor` from a commit that contains the
   executor changes you want. The image build sets the revision label from
   `git rev-parse HEAD`.
2. Record the new version, index digest, revision and platform digests in
   `deploy/code-executor-image.json`.
3. Set the same `vX.Y.Z@sha256:…` default in `docker-compose.yml` and
   `docker-compose.distributed.yml`.
4. Run the verifier with `--source registry` and `--compose` as above, and
   with `--source local` after a `docker pull`.

CI runs only the verifier's offline tests
(`scripts/test_verify_code_executor_pin.py`). The registry check reads Docker
Hub, so it is a release step. A compose file cannot carry the digest of the
image built from it, so the pin always names an earlier build. The check ties
the pin to its recorded revision, not to the commit being released.

**Tag-only versions run by tag.** With `CODE_EXECUTOR_VERSION=local`, or a
release tag such as `v1.60.0`, Compose runs that tag with no digest.
`./bin/update` writes tag-only values:

- It accepts the shipped pin only when `CODE_EXECUTOR_VERSION` is empty and
  the image resolves to exactly the image, tag and digest in the checkout's
  pin record.
- It refuses any other digest, including one written into
  `CODE_EXECUTOR_VERSION`.
- An update writes the plain release tag, so after the first `./bin/update`
  the executor runs by tag. The release's signed manifest then verifies the
  image's digest.

The production overlay (`deploy/docker-compose.production.yml`) requires
`CODE_EXECUTOR_VERSION`, so it always runs by tag.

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
`N` and run `./bin/update setup --mode apply`. For an unattended opt-in,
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
are refused. Setup installs nothing and
changes no global Docker or host setting. When something is missing it prints
`Setup incomplete` with the reason and exits `3`; `./bin/install` still finishes
and exits `3`. Distributed, production, Helm and native Windows installs are not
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
alongside Postgres.

The integration encryption key is kept in `.env` (on Standalone with none in
`.env`, in the `app-data` volume); back it up with the database, because a
database backup cannot be read without its key.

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

### Frontend loads but API calls fail with CORS errors

The UI calls the API at `VITE_HOST_API`, which is unset or wrong: typically
the UI is opened from another machine or a domain while `VITE_HOST_API` still
means `http://localhost:8000` (or your `BACKEND_PORT`). Set it in `.env` (or
your production env file) to the URL the browser reaches the API on, and
recreate the container that serves the UI (`app` in Standalone, `frontend` in
Distributed). The API's own port listens on `127.0.0.1` only: a
`VITE_HOST_API` of `http://<host>:8000` also needs `BACKEND_BIND=0.0.0.0` (or
that address), else the browser's calls are refused; behind a reverse proxy on
the host, keep the default:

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

The code sandbox is not answering, so custom code evaluations will not run.
In Standalone and Distributed it is the `code-executor` container:

```bash
docker compose up -d code-executor
docker compose logs code-executor
```

**A missing API token.** When `CODE_EXECUTOR_API_TOKEN` is unset or under 32
characters on the executor, it answers every request, its health check
included, with `503 API_TOKEN_UNSET`. The container keeps running but reports
unhealthy, and the row is failed in **Production** and a warning in
**Test flight**. A code eval run, **Test Evaluation** included, is refused with
"The code executor has no CODE_EXECUTOR_API_TOKEN (or one under 32
characters), so it refuses every code eval". A backend service with no token,
a different one, or one under 32 characters cannot run code evals either. Set
the same token, at least 32 characters and generated per deployment, on the
`code-executor` service and on every backend service, then restart them.
`./bin/install` and `deploy/setup.sh` generate it into the environment file;
see [Code evals and the sandbox](#code-evals-and-the-sandbox). The log line
`Control server error: [Errno 30] Read-only file system: '/nonexistent'` is
not the cause.

If it starts and immediately exits, `docker compose logs code-executor` says
why. `EGRESS_POLICY_UNAVAILABLE` means it could not set up its network
policy: the platform must give the container `NET_ADMIN` and support
nftables. See also
[`clone: Operation not permitted`](#code-executor-crashes-with-clone-operation-not-permitted).

`code-executor` is not privileged, but code evals fail where Ubuntu 23.10+ or
Docker `userns-remap` block them. Pre-flight therefore also sends
`code-executor` one test evaluation. When `code-executor` answers but that run
does not succeed, the row is a warning in both **Production** and
**Test flight**, so it never blocks Continue, and it reads "Custom code
evaluations will not run:" followed by the run's own reason. The usual one is
"The code sandbox could not start a run on this host". Ubuntu 23.10 and later restrict
unprivileged user namespaces by default
(`kernel.apparmor_restrict_unprivileged_userns=1`), and a Docker daemon
configured with `userns-remap` puts every container inside a remapped user
namespace. The first is a sysctl on the Docker host; the second is set in the
Docker daemon's config (`/etc/docker/daemon.json`). `./bin/install` names
either one before it installs. It also stops when the AppArmor profile the
executor is set to run under is not loaded on the host. On a Linux host with
AppArmor, Docker starts the code executor only once its `fa-code-executor`
profile is loaded: run `sudo bash bin/lib/sandbox-profile.sh`
on the Docker host, or re-run `./bin/install`. Everything else in Future AGI
works; see
[Code evals and the sandbox](#code-evals-and-the-sandbox).

On Helm the sandbox is off by default (`codeExecutor.enabled=false`), and the
check is then skipped; custom code evals are refused while it is off. Turn it
on with `codeExecutor.enabled=true`. The pod is not privileged, but it needs:

- `NET_ADMIN`, which needs a namespace at the Pod Security `privileged` level
  or an equivalent exemption;
- a cluster that allows unprivileged user namespaces;
- the `fa-code-executor` seccomp and AppArmor profiles installed on every node
  it can run on (`codeExecutor.confinement`, default `profiles`).

Where the nodes cannot carry the profiles, `codeExecutor.confinement=relaxed`
runs it with both Unconfined. See
[`deploy/seccomp/README.md`](deploy/seccomp/README.md#helm).

### `code-executor` crashes with `clone: Operation not permitted`

`code-executor` does not use `privileged: true`. nsjail needs unprivileged
user namespaces for each run. On a host that blocks them the executor keeps
running, and each code evaluation fails with "The code sandbox could not
start a run on this host"; see
[Code evals and the sandbox](#code-evals-and-the-sandbox) for the host
settings that cause it.

If nsjail reports `clone(...CLONE_NEWUSER...) failed: Operation not permitted`,
seccomp refused the jail's namespaces. Docker's default seccomp profile
allows them only to a container with `CAP_SYS_ADMIN`, and the executor does
not have it. The executor must run under `deploy/seccomp/fa-code-executor.json`
(the default) or with `CODE_EXECUTOR_SECCOMP_PROFILE=unconfined`. Any other
profile named there must allow the same calls.

`mount('/', '/', NULL, MS_REC|MS_PRIVATE, NULL): Permission denied` means
AppArmor refused the jail's mounts. Docker's `docker-default` profile refuses
them, and so does an unconfined executor on a host that restricts unprivileged
user namespaces. Run it under `fa-code-executor` or
`fa-code-executor-relaxed`, loaded on the host; see
[Code evals and the sandbox](#code-evals-and-the-sandbox).

The container also needs `NET_ADMIN`, which Kubernetes Baseline and
Restricted Pod Security do not allow.

### JavaScript code evals fail with `JavaScript evals need Node.js`

The `code-executor` image runs JavaScript as well as Python, so this error
comes from an executor without Node.js, such as one that `CODE_EXECUTOR_URL`
in `.env` points at. In Standalone, remove `CODE_EXECUTOR_URL` from `.env` so
the app uses `code-executor`, then run `docker compose up -d`. See
[Code evals and the sandbox](#code-evals-and-the-sandbox).

### Code evals fail with `Code executor unavailable`

Code evals run only on `code-executor`, whatever `CODE_EXECUTOR_LOCAL_FALLBACK` is set to. When the workers cannot reach it (container not running, wrong `CODE_EXECUTOR_URL`), each code eval returns this error instead of a score. Start it with `docker compose up -d code-executor` and check `docker compose logs code-executor`.

If your platform cannot run `code-executor`, custom code evals do not run there. An HTTP error, timeout or invalid response from a running `code-executor` is returned as an eval error.

### No Agent infrastructure (Omega) group, or `/omega/api/healthz` answers `{"live":false}`

Check in this order, with your UI's URL in place of `https://app.example.com`:

1. `curl -sS https://app.example.com/omega/api/healthz`. `{"live":false}` is
   the UI's own nginx: no gateway is routed there, and no Compose install
   starts one. Start it and route `/omega/api` to it:
   [Omega gateway (optional)](#omega-gateway-optional). `{"live":true}` means
   the route works; go on.
2. `VITE_OMEGA_CONSOLE` set to `0` or `false` hides the group whatever the
   gateway answers; leave it unset (follow the gateway) or set `1`. The UI
   asks the gateway once per page load, so reload after adding the route.
3. The group lists only products your organisation is admitted to, and every
   product starts dark: admit it with `omega_rollout` (step 4 of
   [Omega gateway (optional)](#omega-gateway-optional)). Until then Omega
   requests get `404 product_not_admitted`.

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
