# FutureAGI E2E

End-to-end flows that drive the whole product as one running system: a Chromium browser against the
production frontend image, the real Django API, the real fi-collector, the real agentcc-gateway, and
the real datastores (Postgres, ClickHouse, Temporal, Redis, MinIO) plus the PeerDB CDC
mirrors that carry eval and annotation data from Postgres into ClickHouse. Every flow asserts what
the user sees **and** the backend state that must exist behind it. The only fake in the stack is the
LLM provider, mocked at the HTTP boundary _behind_ the real gateway, so routing, streaming and cost
accounting still execute. This workspace is standalone — its own `package.json`, `yarn.lock` and
Playwright config — and it imports nothing from `frontend/` or `futureagi/`.

```
┌───────────────────────────  your laptop / CI runner  ───────────────────────────┐
│                                                                                 │
│  @playwright/test (e2e/)                                                        │
│  ├── browser (Chromium) ────────────────► frontend :3100  (nginx, prod build)   │
│  ├── ApiClient (provisioning, API lane) ► backend  :8100  (Granian)             │
│  ├── OTLP seeder (lib/otlp.ts) ─────────► fi-collector :24318 /v1/traces        │
│  └── StateProbe ──┬──────────────────────► backend API   (preferred lane)       │
│                   ├──────────────────────► ClickHouse :28123 (HTTP)             │
│                   └──────────────────────► Postgres   :25432                    │
│                                                                                 │
│  docker compose -p futureagi-e2e                                                │
│    postgres · clickhouse · redis · minio · temporal                              │
│    backend · worker (ALL_QUEUES) · frontend · fi-collector · observation consumer                       │
│    agentcc-gateway ──► mock-llm (OpenAI-compatible, deterministic, no host port) │
│    backend / worker ─► mock-slack (OAuth and chat, host :28081)                  │
│    browser ─► frontend /ingest/ ─► posthog-flags (PostHog cohort only, :28086)   │
│    peerdb (catalog · temporal · flow-api · flow-workers · server · minio · init) │
│      └── CDC mirrors PG→CH: tracer_eval_logger, model_hub_score, datasets,       │
│          prompts, simulate, usage_apicalllog …                                   │
│                                                                                 │
│  deliberately NOT started: serving · sized workers · peerdb-ui   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

Both harness stacks start the dedicated `code-executor` and set
`CODE_EXECUTOR_LOCAL_FALLBACK=false`; they never execute evaluator code in a worker.
`EVAL-E2E-016` uses the shipped templates to check link format entirely offline.
Owned HTTP listeners remain only as negative witnesses: both complete journals must
stay empty after every browser submission and the Temporal harness task. The executor
only joins internal Docker networks, with no default route. `allowed.example` and
`worker-allowed.example` resolve to the listeners at public-numbered `11.23.0.10`
and `11.23.0.11` **inside those networks**, not on the internet; `private.example`
resolves to the first listener's private interface. These aliases and local redirects
make an accidental destination request observable without contacting a real third party.
The listeners never make outbound requests. Their loopback-only journals are at
`http://127.0.0.1:28082/requests` and `http://127.0.0.1:28083/requests`
(`E2E_LINK_CANARY_URL` and `E2E_LINK_WORKER_CANARY_URL` in attach mode).
The browser's local-only request guard remains in place as an additional boundary.

`harness/link-executor-egress.spec.ts` checks the executor's network-on mode. It starts
the stack's executor image a second time, privileged, with `CODE_EXECUTOR_ALLOW_NETWORK=1`,
on two spec-owned networks: a bridge with a route out and a DNS stub
(`stack/egress-dns/server.mjs`), and an internal public-numbered /24 with an owned
listener. Python, JavaScript, `ctypes` and child-interpreter evals must fail to reach
metadata, loopback, IPv6, the listener (by address, by name and by a name whose answer
changes) and non-DNS UDP. A public HTTPS GET must succeed; set `E2E_OFFLINE=1` on a
runner with no internet to skip that one case. The spec removes its containers and
networks when it ends.

Error Feed Slack flows use the local mock Slack OAuth/API service and inspect its captured messages at
`http://localhost:28081/messages`. They seed issue transitions through the authenticated
`POST /tracer/e2e/feed-issue/` route, which exists only in the distributed E2E backend image.
That image also supplies its own Error Feed entitlement in E2E-only settings; neither fixture is
present in the product image. The E2E API and worker share a test-only integration encryption key
so the worker can decrypt the connection created during OAuth.

The nine escalation flows and three source-harness cases instead use the
[entitled Error Feed profile](../docs/error-feed/escalation.md#managed-e2e-profile).
CI runs them in a separate path-selected job, not on the ordinary shards.

Eval results, annotation scores and the dataset/simulation dashboards reach ClickHouse **only**
through the PeerDB mirrors — Django writes those rows to Postgres alone. That is why PeerDB is part
of the stack and why anything asserting on them needs a CDC-sized poll budget.

---

## Quickstart

```bash
# once, from e2e/
yarn install
npx playwright install chromium

# from the repo root
bin/e2e build backend        # include the E2E-only issue seeder and entitlement in a local image
bin/e2e up                   # boot the isolated futureagi-e2e stack
bin/e2e test                 # run the whole suite against it
bin/e2e test flows/observe/  # or one area
bin/e2e test --grep @smoke   # or one tag
bin/e2e test flows/error-feed/  # Slack alert creation, delivery, and management
E2E_RECORD_VIDEO=1 bin/e2e test flows/error-feed/  # save browser recordings in test-results
```

`bin/e2e up` composes `docker-compose.distributed.yml` (the distributed topology) with `e2e/stack/docker-compose.e2e.yml`, using
`e2e/stack/e2e.env` and the Compose project name `futureagi-e2e` (override with
`E2E_COMPOSE_PROJECT` to keep a separate test volume). It starts an explicit service
list — kept in `SERVICES` in `bin/e2e` so the trimmed set is visible in one place, with
`COMPOSE_PROFILES=peerdb` in the env file making the profile-gated PeerDB services startable by
name. The overlay itself is thin: it adds the `mock-llm` and `mock-slack` services, caps ClickHouse at 3 GB (it is the
first thing an out-of-memory runner kills), sets `restart: "no"` on backend and worker so a crash
loop fails the run loudly instead of hiding, and gives collector and observation consumer the same image tag. `up` returns
only after this readiness sequence passes:

1. `docker compose up -d --wait --wait-timeout 300` — every datastore healthcheck, including
   Temporal's slow first boot.
2. `GET http://localhost:8100/health/` — the backend is up **and** migrated (600 s budget).
3. `SELECT count() FROM spans LIMIT 0` over ClickHouse HTTP — the Django ClickHouse boot hook
   logs-and-continues on failure, so `/health/` alone can pass with a missing CH schema.
4. Both observed-attribute indexes must exist in the isolated catalog database.
5. `GET http://localhost:3100/` — nginx is serving the frontend.
6. `peerdb-init` is force-recreated, must exit 0, **and** its log must contain no unexpected
   `ERROR:` lines (180 s budget). Ordering matters: mirrors can only be created once the backend's
   migrations have created the tables they replicate.

Ready looks like this, followed by the PeerDB step:

```
E2E stack ready: app http://localhost:3100  api http://localhost:8100
Waiting for peerdb-init (CDC mirror setup) ...
```

**Timing.** A cold boot on a laptop (fresh volumes, images pulled) takes about 8–9 minutes; the
backend alone spends roughly 6.5 of those minutes on first-run migrations before `/health/` answers,
which is why the budget is 600 s and not 300. Warm boots are far quicker. The suite itself is fast:
the two Observe flows run together in 8–19 s, and the eval flow — the slowest, because it waits out
CDC — takes 20.6–58.5 s (21.1 s in the run recorded for this document).

Ports come from `e2e/stack/e2e.env` and are chosen to collide with neither a normal dev stack nor
`futureagi-test` (1xxxx), so the E2E stack can run side by side with both:

| Service                       | Port          | Service                  | Port          |
| ----------------------------- | ------------- | ------------------------ | ------------- |
| frontend                      | 3100          | Postgres                 | 25432         |
| backend                       | 8100          | ClickHouse HTTP / native | 28123 / 29000 |
| agentcc-gateway               | 28090         | Redis                    | 26379         |
| fi-collector OTLP HTTP / gRPC | 24318 / 24317 | MinIO API / console      | 29005 / 29006 |
| observation Kafka             | 29093         |                          |               |
| fi-collector admin            | 29464         | Temporal                 | 27233         |
| peerdb-server                 | 29900         | peerdb-ui (not started)  | 23001         |

Always address the stack as `localhost`, never `127.0.0.1`: login skips reCAPTCHA only when the
request `Host` contains `localhost`.

Other subcommands:

```bash
bin/e2e ui                   # Playwright UI mode against the running stack
bin/e2e report               # open the last HTML report
bin/e2e ps                   # compose ps for the futureagi-e2e project
bin/e2e logs --tail 200      # compose logs (add a service name to narrow)
bin/e2e compose <args>       # raw compose passthrough with the e2e env file/project
bin/e2e down                 # stop the stack;  bin/e2e down -v  also wipes volumes
```

---

## The three ways to run it

### 1. Managed (the default)

`bin/e2e` owns the stack and the harness talks to it on the ports above — no environment variables
needed. Managed mode runs the **published** `:latest` images, so it verifies the released system,
not your working tree. Use it for writing flows, for reproducing a CI failure, and as the baseline.

### 2. Attach — point the harness at a stack you already have

Every endpoint in `lib/env.ts` is overridable, so the suite can run against any stack (your normal
dev stack, a remote environment, a second E2E stack):

```bash
E2E_APP_URL=http://localhost:3000 \
E2E_API_URL=http://localhost:8000 \
E2E_COLLECTOR_URL=http://localhost:4318 \
bin/e2e test flows/observe/trace-ingestion.spec.ts
```

| Variable                   | Default                                                      | Needed for                                |
| -------------------------- | ------------------------------------------------------------ | ----------------------------------------- |
| `E2E_APP_URL`              | `http://localhost:3100`                                      | every browser step (`baseURL`)            |
| `E2E_API_URL`              | `http://localhost:8100`                                      | provisioning and the API assertion lane   |
| `E2E_COLLECTOR_URL`        | `http://localhost:24318`                                     | OTLP trace seeding                        |
| `E2E_GATEWAY_URL`          | `http://localhost:28090`                                     | the mock-LLM harness self-test            |
| `E2E_CH_URL` / `E2E_CH_DB` | `http://localhost:28123` / `default`                         | storage-lane ClickHouse assertions        |
| `E2E_CH_PASSWORD`          | `e2e-clickhouse-password`, the managed stacks' `CH_PASSWORD` | the same, as ClickHouse user `default`    |
| `E2E_CATALOG_CH_URL`       | `E2E_CH_URL` (or its default above)                          | optional separate catalog ClickHouse host |
| `E2E_CATALOG_CH_DB`        | `property_catalog`                                           | optional catalog database override        |
| `E2E_PG_URL`               | `postgresql://futureagi:futureagi@localhost:25432/futureagi` | storage-lane Postgres assertions          |

Any flow with storage-lane assertions needs `E2E_CH_URL` and `E2E_PG_URL` as well — pointed at the
attached stack's stores. If you omit them the probe hits the managed stack's ports and the spec
fails at the probe, by design: there is no silent skip.

The existing-customer `test` (see Fixtures below) dates its org through `E2E_PG_URL`, so any flow on
it needs `E2E_PG_URL` too. Once the Simulate restriction (#3502) is in, the attached backend must also
set `RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF=2026-10-01T00:00:00Z`, as both overlays and the root
`docker-compose.dev.yml` do, or SIM-E2E-001 and `harness/provisioning.spec.ts` fail.

For split-store attachments, set `E2E_CATALOG_CH_URL` and/or `E2E_CATALOG_CH_DB`
for catalog assertions (`probe.catalogCh()`). Source assertions (`probe.ch()`)
continue to use `E2E_CH_URL` / `E2E_CH_DB`. Catalog queries use unqualified table
names so the selected catalog database applies; neither override is required for
the managed stack.

Attach mode is for **iteration**, not for verdicts. It never exercises the nginx artifact or the
runtime `window.__FUTURE_AGI_CONFIG__` injection that the shipped frontend image performs, and the
stack it points at may be configured differently in a dozen ways.

### 3. Testing your local code

Managed mode pulls `:latest`, so local changes are injected by building them into the same
production images CI and users run:

```bash
bin/e2e build backend     # futureagi/future-agi:e2e-local   (futureagi/Dockerfile.oss, context futureagi/)
bin/e2e build frontend    # futureagi/frontend:e2e-local     (context frontend/)
bin/e2e build collector   # futureagi/fi-collector:e2e-local (context fi-collector/)
bin/e2e build executor    # futureagi/code-executor:e2e-local (futureagi/code-executor/)
bin/e2e build all         # all four
```

Each build prints the line to run next; the stack picks the images up through these variables:

| Built target | Variable to set on `bin/e2e up`      | Also retags            |
| ------------ | ------------------------------------ | ---------------------- |
| `backend`    | `FUTURE_AGI_VERSION=e2e-local`       | the `worker` container |
| `frontend`   | `FRONTEND_VERSION=e2e-local`         | —                      |
| `collector`  | `E2E_FI_COLLECTOR_VERSION=e2e-local` | observation consumer   |
| `executor`   | `CODE_EXECUTOR_VERSION=e2e-local`    | —                      |

```bash
bin/e2e build all
FUTURE_AGI_VERSION=e2e-local FRONTEND_VERSION=e2e-local E2E_FI_COLLECTOR_VERSION=e2e-local CODE_EXECUTOR_VERSION=e2e-local bin/e2e up
bin/e2e test
```

The E2E overlay sets the collector and observation consumer image together through
`E2E_FI_COLLECTOR_VERSION`, so both run the same observation protocol.

**The Insights hub UI flag.** Every E2E CI leg builds the same default `frontend` image and
reuses the single `:frontend` layer cache (`e2e-cache.yml`). The ordinary legs of `e2e-ci.yml`
and `e2e-stack-profile.yml` pass `VITE_INSIGHTS_HUB=on` into the container at runtime
(`docker-compose.e2e.yml` / `docker-compose.standalone-e2e.yml` -> `frontend/docker-entrypoint.sh`
writing `/config.js`), so the `flows/insights-hub/` specs (`INSIGHTSHUB-E2E-nnn`) run in the
ordinary suite. Local `bin/e2e build frontend` and `bin/e2e build standalone` also bake both
flags on as build-time defaults; `bin/install --from-source` and production builds keep the
Dockerfile default, `off`. With the flag on, hand-off links still open the Observe Insights and
Ask pages, so the existing Observe flows keep their URLs.

**Which one to use when.**

- _Frontend iteration_: author and debug specs in **attach mode** against your dev stack — hot
  reload makes the loop instant. Then `bin/e2e build frontend` and a managed run before you push,
  because that is the only run that exercises the artifact users get.
- _Backend iteration_: `bin/e2e build backend` each cycle. Rebuild cost is small — `Dockerfile.oss`
  installs dependencies from `requirements.txt` in an earlier layer, so an edit re-runs only the
  `COPY . .` layer — and the production image keeps the readiness contract honest by running
  migrations. (The collector is a cached Go build, the cheapest of the three; the frontend re-runs
  the full Vite production build every time and is the slowest by far.)
- _Before pushing_: `bin/e2e build all`, then validate fresh installation and retained-data
  upgrade behavior. Only reset volumes belonging to your explicitly disposable test project.

**Why not the dev overlay.** `docker-compose.distributed.dev.yml` looks like the obvious vehicle for local code
and is not one. It hardcodes `FAST_STARTUP: "true"` in `environment:`, which cannot be overridden
from an env file and which _skips migrations_ — on fresh volumes the stack comes up unmigrated. It
serves a Vite dev server instead of the nginx artifact the product ships, it shares the `:dev` image
tags with any dev stack you are running, and its `--reload` watcher restarts the backend mid-test.
Attach mode covers the hot-reload need without any of that. In CI none of this applies: the workflow
builds `:e2e-ci` images from the PR's own code.

### The Standalone stack (`E2E_STACK=standalone`)

With `E2E_STACK=standalone`, every `bin/e2e` subcommand targets the Standalone setup instead:
`docker-compose.yml` (one `app` container that runs the API, the workers, the gateway, the collector
and the UI, next to Postgres and ClickHouse) plus `e2e/stack/docker-compose.standalone-e2e.yml`,
with `e2e/stack/standalone-e2e.env`, as Compose project `futureagi-e2e-standalone`. The harness
ports are the same, so run only one of the two stacks at a time. Its images are built from this
checkout by `bin/lib/build-local.sh`, the recipe of `./bin/install --from-source`, tagged with
that env file's `FUTURE_AGI_VERSION` (`e2esa`) instead of `local`:

```bash
bin/e2e build standalone             # slim backend, frontend, fi-collector, agentcc-gateway, then futureagi/standalone
E2E_STACK=standalone bin/e2e up
E2E_STACK=standalone bin/e2e test
E2E_STACK=standalone bin/e2e down -v
```

`bin/e2e build standalone-app` is the last step on its own: it assembles `futureagi/standalone`
from the four component images already built with that tag. The managed-mock inspection
(`lib/managed-mock.ts`) checks the Standalone stack against its own spec
(`lib/managed-mock-standalone.ts`). The Distributed-only background attestation is skipped there.

### The live observed-catalog backfill harness (`harness/catalog-backfill.spec.ts`)

`lib/catalog-lifecycle.ts` drives the real `fi-observed-catalog-backfill` binary against a running
stack. Because it starts containers, it refuses to run against anything it was not explicitly
pointed at: nothing here has a default, and every guard fails closed.

| Variable                  | Required for              | Meaning                                                                                                                                                                                     |
| ------------------------- | ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `E2E_H5_LIVE`             | the live run              | Must be `1`. Without it only the offline `@h5-guard` assertions run.                                                                                                                        |
| `E2E_H5_DOCKER_CONTEXT`   | the live run              | The Docker context of your approved local runtime. `DOCKER_CONTEXT` must equal it.                                                                                                          |
| `E2E_H5_DOCKER_SOCKET`    | the live run              | That context's `unix:///` socket. The manifest and the live context must both match it.                                                                                                     |
| `E2E_H5_RUNTIME_MANIFEST` | the live run              | Absolute path to a run manifest **outside the checkout** holding the machine pins.                                                                                                          |
| `E2E_H5_CH_USER`          | the live run              | A SELECT-only ClickHouse user. `default`/`admin`/the catalog writer are rejected.                                                                                                           |
| `E2E_H5_CH_PASSWORD`      | the live run              | That user's password. There is no credential fallback.                                                                                                                                      |
| `E2E_H5_AUDIT_CONTAINER`  | Kafka images without CLIs | `1` to allow the task-owned audit container when the broker lacks the shell tools.                                                                                                          |
| `E2E_H5_EXPECT_WRONG`     | fallibility proofs only   | Injects one deliberate defect so a passing assertion can be shown to fail. One of `source-id`, `preview-count`, `checkpoint`, `index-value`, `api-type`, `late-time`; unset for a real run. |

`E2E_H5_DOCKER_CONTEXT` names the context; it does not create one. Declare the context you actually
run this stack under, and export the same value as `DOCKER_CONTEXT` so the harness and the `docker`
CLI cannot drift apart. `DOCKER_HOST` and `DOCKER_TLS_VERIFY` must be unset — the harness only ever
attaches to a local runtime.

`E2E_H5_DOCKER_SOCKET` is the endpoint that context resolves to — read it from
`docker context inspect "$E2E_H5_DOCKER_CONTEXT" --format '{{.Endpoints.docker.Host}}'`. It must be an
absolute `unix:///` path, so a TCP daemon can never be an approved runtime, and it is compared for
exact equality twice: the run manifest's `socket` must equal it, and so must the endpoint the live
context reports at preflight. Any container runtime that exposes a Unix socket works — the harness
has no preference between Colima, Docker Desktop, OrbStack, Rancher or a plain dockerd.

---

## Writing a flow

The `writing-e2e-flows` skill (`/writing-e2e-flows` in Claude Code, `$writing-e2e-flows` in Codex)
walks a developer through this section, the design doc, and the proof-of-done loop; `reviewing-prs`
applies the coverage rule below plus the team standards.

A flow is one user goal, start to finish, asserted in the UI and in the backend state behind it.
Specs live in `flows/<area>/<name>.spec.ts`; the directory is the area and the catalog groups by it.

```ts
import { request } from "@playwright/test";
import { test, expect } from "../../lib/fixtures";
import { sendTrace } from "../../lib/otlp";
import { POLL } from "../../lib/state-probe";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";

test(
  "OBS-E2E-001: SDK trace appears in Observe with coherent backend state",
  {
    tag: ["@flow", "@smoke"],
    annotation: flowAnnotation({
      id: "OBS-E2E-001",
      area: "observe",
      userGoal:
        "A developer sends a trace from their app and inspects it in Observe",
      steps: [
        "send an OTLP trace with the org API key",
        "open Observe project list" /* … */,
      ],
      backendChecks: [
        "project row auto-created in PG tracer_project, scoped to the actor org" /* … */,
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    /* … */
  },
);
```

### Fixtures (`lib/fixtures.ts`)

- **`actor`** — _worker-scoped_. Provisions a clean account through the test-image-only
  `/accounts/e2e/clean-signup/` endpoint (no demo rows or pending seed request).
  The public `/accounts/signup/` still seeds demos and is exercised by AUTH-E2E-004.
  Creates a brand-new user on a brand-new org
  (`e2e-w<workerIndex>-<runId>@futureagi.com`), logs in, resolves the organization and default
  workspace, and mints the org API/secret key pair. The `futureagi.com` domain keeps
  organization naming consistent. One org per worker makes full parallelism safe
  without truncating anything. It carries
  `actor.api` — an `ApiClient` already sending `Authorization`, `X-Organization-Id` and
  `X-Workspace-Id`. Both stacks set `RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF` to
  2026-10-01T00:00:00Z, so once the Simulate restriction (#3502) is in, this org is a new
  customer's: in Simulate it sees only Environments.
- **The existing-customer `test`** (`lib/existing-customer.ts`) — the same fixtures, but `actor`'s org
  is dated 2026-09-30, before the cutoff, so it keeps every Simulate page. Import `test` and `expect`
  from it instead of `lib/fixtures` only for a flow that needs something new orgs lose (Agent
  Definition, Scenarios, Run Simulation, a prompt's Simulation tab, Observe's Replay actions), in a
  spec file of its own: `flows/observe/agent-call-log-pager.spec.ts` is the example.
  `harness/existing-customer.spec.ts` pins it.
- **`page`** — the built-in fixture, but its `context` is overridden to run `authInitScript` before
  any app code: it seeds `localStorage.accessToken/refreshToken/rememberMe` and
  `sessionStorage.organizationId/workspaceId`, so specs start already signed in. A spec that tests
  the login UI itself must _not_ use this fixture — `flows/auth/login.spec.ts` imports Playwright's
  base `test` for exactly that reason.
- **`probe`** — _test-scoped_ `StateProbe`, bound to the actor so API-lane reads carry the right
  org/workspace headers. Disposed automatically.
- **The page sign-in `test`** (`lib/page-sign-in.ts`) — for a flow that signs in through the
  sign-in page, as a customer does. The worker `actor` is provisioned the same way, with its
  organization set up, but the browser starts signed out: no init script, cookies or saved storage
  state. The flow calls `signInThroughPage(page, actor)`, which types the email and password on
  `/auth/jwt/login` and waits until the app leaves `/auth/`. `harness/page-sign-in.spec.ts` pins it.
  **Gap:** it gives one actor. A flow with a second user (the `lib/scope-actors.ts` shape) has no
  page sign-in path for that user yet; until a helper for it exists, such a flow stays on the
  fixture it uses now.
- **The licensed page sign-in `test`** (`lib/licensed-page-sign-in.ts`) — the page sign-in `test`
  with its worker `actor` replaced by a licensed customer, whose email starts with `e2e-licensed-`,
  so the test image allows Instant eval, Insights and the Turing models for its organization
  (`stack/backend/settings_e2e.py`). The browser still starts signed out and the flow calls
  `signInThroughPage(page, actor)`. Use it for a browser flow on a licensed feature, such as the
  Insights hub; `lib/licensed-customer.ts` stays the choice for a browserless test.
  `harness/licensed-page-sign-in.spec.ts` pins it.

`ApiClient` throws `ApiError{status, path, body}` on any response ≥ 400. Never add `||` fallback
chains for response fields: read the serializer (or capture one live request), and code against the
one real envelope.

### The flow annotation is a contract

`flowAnnotation({ id, area, userGoal, steps, backendChecks })` plus the `@flow` tag is what puts a
spec in the flow catalog — the catalog is _generated_ from these annotations, so an annotation that claims a
step the spec does not perform, or a backend check it does not assert, is a bug in the same way a
wrong assertion is. Update the annotation in the same commit as the spec. `id` follows
`<AREA>-E2E-<nnn>` (`AUTH-`, `OBS-`, `EVAL-`, …), must be unique, and `area` must equal the
`flows/<area>/` directory. Add `@smoke` to flows worth running as a fast subset.

### The three assertion lanes

Assert in as many lanes as the flow has meaning in, from the outside in:

1. **UI lane** — what the browser shows: `page.getByRole(...)`, `page.getByText(...)`, grid cells.
2. **API lane** — `probe.apiList(path, params)` against _the same list endpoint the UI calls_, which
   exercises the real ClickHouse dispatch and query builders. This is the preferred non-UI lane;
   `OBS-E2E-002` uses it to prove the filtered table and the API agree row for row.
3. **Storage lane** — `probe.ch()` / `probe.pg()`, for cases where the write-path _shape_ is the
   contract: org scoping, foreign keys, curated-table rows, CDC arrival. Read these tables with
   `FINAL`: `spans` is a ReplacingMergeTree, and so is any CDC-fed table whose Postgres row is
   updated through a lifecycle — an eval entry moves pending → running → terminal, a mirror sync
   lands each version in ClickHouse, and an unmerged read hands you the stale one. ClickHouse
   queries bind parameters server-side (`WHERE trace_id = {t:String}`), Postgres queries use `$1`
   placeholders. The probe is read-only — it never mutates and never truncates.

Everything downstream of a write is eventually consistent, so poll with the shared budgets in
`lib/state-probe.ts` rather than inventing timeouts:

| Budget              | Timeout | Covers                                                                                                                                                                         |
| ------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `POLL.SPAN_VISIBLE` | 15 s    | collector-written spans: OTLP POST → row readable in ClickHouse (measured 1.6–2.6 s; the collector's batch ticker dominates)                                                   |
| `POLL.EVAL_RESULT`  | 90 s    | a Temporal eval task reaching `completed` — the schedule ticks every 10 s, plus worker latency                                                                                 |
| `POLL.CDC_VISIBLE`  | 180 s   | any read of a CDC-fed table (`tracer_eval_logger`, `model_hub_score`, …): PG write → PeerDB mirror → ClickHouse. ~20.7 s typically, but observed past 90 s under parallel load |
| `POLL.ASYNC_JOB`    | 60 s    | generic Temporal workflow completion                                                                                                                                           |

Pick by _what you are waiting on_, not by which flow you are writing: `SPAN_VISIBLE` for anything
the collector writes, `EVAL_RESULT` for a Temporal eval task's own status, and `CDC_VISIBLE` for
every table the PeerDB mirror feeds — eval results, annotation scores, the dataset and simulation
dashboards. A flow that waits on a Temporal job _and then_ reads the row it produced out of
ClickHouse spends both budgets, in sequence.

```ts
await expect
  .poll(async () => {
    const rows = await probe.ch<{ n: string }>(
      "SELECT count() AS n FROM spans FINAL WHERE trace_id = {t:String}",
      { t: seeded.traceId },
    );
    return Number(rows[0].n);
  }, POLL.SPAN_VISIBLE)
  .toBe(seeded.spanIds.length);
```

The per-test timeout is 120 s, so a flow whose budgets can outrun it raises its own ceiling with
`test.setTimeout(...)` rather than lifting the project default for everyone. `EVAL-E2E-001` is the
case in point: it waits out `EVAL_RESULT` (90 s) for the task to complete and then `CDC_VISIBLE`
(180 s) for the row to reach ClickHouse — 270 s worst case before seeding and the UI step — so it
sets `test.setTimeout(300_000)`.

`UI_READY` (60 s in the observe flows) is **one browser action's** first-paint budget, not a
stage's. A stage that chains many actions — a property picker exercised for twenty searches, an
inspection that loads several pages — must be split so that each action (or each short chain
that shares one page load) is its own `test.step(..., { timeout: UI_READY })`; the stage itself
is then bounded by the flow's `test.setTimeout` ceiling, which counts every such step in its
arithmetic. One 60 s budget over twenty actions fails on the shared CI runner at exactly 60.0 s,
at whichever action happens to be running, and reads as three different bugs on three runs.

### Locators

Role, label and text first — the frontend is MUI, its components are accessible, and this is the
same priority `frontend/TESTING.md` states. Reach for `data-testid` only where the semantics are
genuinely ambiguous (AG Grid cells, chart toolbars, filter-panel option lists), add it to product
code as its own small PR, and keep it out of everything else: there is no blanket testid retrofit.
Where a grid column is the subject, addressing the cell directly
(`page.locator('.ag-row [col-id="span_name"]')`) is clearer than a text match that could hit a
tooltip.

### Naming, isolation and cleanup

The `actor` is shared by every spec in a worker, so anything a spec creates must be unique to that
spec: name it `e2e-<flow>-${testInfo.workerIndex}-${Date.now().toString(36)}` and assert against
that name, never against "the first project". Nothing global is ever deleted, and no flow tears
down another flow's data; isolation comes from the fresh per-worker org plus unique names. When you
want a genuinely clean slate, wipe the stack: `bin/e2e down -v && bin/e2e up`.

### Every assertion must be able to fail

An assertion that cannot fail is worse than no assertion, because it reads as coverage. Concretely:

- Assert **exact sets**, not "contains": `await expect(spanNames).toHaveText([alpha])` proves the
  filter excluded the other trace; `toContainText` would pass with the filter broken.
- Anchor on a value **you** minted and that exists nowhere else. `EVAL-E2E-001` puts a random
  `e2e-verdict-<suffix>` string into the judge prompt and then finds it in ClickHouse, which proves
  the entire prompt → gateway → mock → parse → Postgres → CDC → ClickHouse path ran.
- Measure **deltas** where a pre-existing row would satisfy the check: `AUTH-E2E-001` counts active
  auth-token rows before the UI submit and requires the count to grow, because API provisioning has
  already created some.
- Poll a **state**, not a **count**, where failure has a state: the eval flow polls for
  `status = 'completed'`, so a row that arrived and failed is distinguishable from a row the mirror
  has not delivered yet.

### Skills v1.1 transport fixtures

The managed overlays start `skills-fakes` on container port 8080 and host
`127.0.0.1:${E2E_SKILLS_FIXTURE_PORT:-28085}`. `lib/skills-fixtures.ts` registers an
isolated synthetic-credential namespace, declarative OpenAI tool/answer rules and
recorded synthetic GitHub metadata/ref/archive responses. Unknown credentials,
unrecorded URLs and ambiguous rules fail closed; the service never proxies live
GitHub or model providers. Dispose only the namespace your test created. Its
bounded ledger records request/response hashes and synthetic protocol messages,
never authorization headers. Do not send private inputs or real provider keys.

Only the E2E settings module reads `E2E_SKILLS_FIXTURES=1`. Its app config wraps the
transport at the last boundary, preserving the actual scoped connection resolver,
LiteLLM protocol normalization, reservations, native `tasks_l` workflow, GitHub
parser, shared rate budgets, rights checks and source/draft CAS. The fake endpoint
is a fixed internal address, not a configurable production endpoint. The test
settings' `gpt-4o-mini` entry qualifies this fixture protocol only; it does not add
a model to the production verified list. API and workers must use the same E2E
settings. The same switch turns on paid Skills assistance (`SKILLS_ASSIST_ENABLED`,
off in production settings) against the same fake. An assistance request that
carries files (draft, description and revise) has no `request` field: its whole
user message is the canonical payload `{name, files, ...}`, so a rule matches it
by the skill's immutable `name` and tells those kinds apart with `system_text`
(SKILLS-E2E-155 revises a skill from failing test cases this way). A summary
request sends `{name, diff}` with no files, so no rule matches it. Both overlays use the image's pinned local LiteLLM price map, rather
than fetching a moving GitHub price catalog. Standalone uses read-only test-overlay mounts; Distributed copies these
modules into its E2E backend image. Neither changes the normal backend image.

Qualify this seam before writing dependent flows:

```bash
node --test e2e/scripts/skills-fakes.test.mjs
PYTHONPATH="$PWD/futureagi" flock /tmp/ctxhub-pytest.lock \
  futureagi/.venv/bin/python -m pytest e2e/stack/backend/test_skills_transport.py
E2E_STACK=standalone bin/e2e test harness/skills-v11-transport.spec.ts --workers=1
```

`e2e/stack/backend/prove_skills_boundary.py` additionally runs in separately built
normal and E2E backend containers, with networking disabled. Its `production`,
`overlay-off` and `overlay-on` modes assert module absence/presence, switch
inertness, unchanged real endpoint selection and preservation of no-retry flags.
Mount only that probe file read-only, set `PYTHONPATH=/app/backend` and
`NO_STARTUP_DB_MUTATIONS=true`, and invoke it with the container's Python. A fake
run is not real-provider verification, GitHub conformance or native-agent evidence.
The GitHub seam keeps the production **60-second ref/metadata freshness** and
**3/org, 10/Skills, 50/global REST calls per hour** (including lower deployment
limits). `SkillsFixtures.advanceGitHubTime(seconds)` advances only that scenario's
GitHub cache/rate-policy time, by a positive integer up to seven days in total.
Every operation reads a frozen clock from the owner of its recorded repository.
Real Redis counters and single-flight leases remain in use, namespaced per scenario;
no shared cache is cleared and no limit is raised. The clock starts at a fixed hour.
Advancing 60 seconds expires freshness; advancing 3600 seconds also opens the next
budget period. The real socket/job deadlines, preview expiry and all other scenarios
are unaffected. Call the control only after prior work has settled; it is not a
concurrent clock scheduler. Unknown/disposed fixture policies fail closed.

Changing a recording alone must still return the cached SHA. The transport harness
checks that behavior at 59 seconds, refusal of the fourth organization REST request
at 60 seconds, then fresh resolution with the paired ETag after period rollover.
The update flow advances one period before root continuation and the later update,
so the continuation cannot pass merely by hitting a fresh ref cache. This models
a later user check without sleeps, SQL changes or treating `unchanged_commit` as
proof of replacement. Only the E2E overlay installs the clock/cache adapters; the
normal image and the disabled overlay retain the original clock and cache policy.

### Skills label consequences

The bootstrap registers `record-skill-label-consequences` along with every other schedule. It
fires every 900 s, epoch-aligned, on `tasks_l`, which the `ALL_QUEUES` worker serves. Its job does
nothing unless `SKILLS_LABEL_CONSEQUENCES_ENABLED` is on (off in `settings.py` until a deploy turns
it on). Both overlays set it to `true` on the processes that run Skills: Distributed `backend`,
`worker` and `worker-tasks-l`, and the Standalone `app`.

A move settles early only as `regressed`, which needs at least 30 traces from one agent on each
side. `SKILLS-E2E-154` sends that evidence as OTLP `skill.load` spans and then starts the
registered schedule with the operator command
(`python manage.py register_temporal_schedules --trigger record-skill-label-consequences`) in the
backend container, and the worker runs the real activity. Like `./bin/dev manage`, that one `docker
exec` sets `NO_STARTUP_DB_MUTATIONS=false`, which local stacks need for an explicit management
command; the container's own processes keep it `true`. The flow triggers once per attempt, at
most twice, and between triggers only reads the move's consequence row. A run that reads the move
before its after-move traces are readable parks it for an hour. To avoid that, the flow moves the
label and sends those traces inside one gap between scheduled runs: at least 120 s after a slot,
which covers a run that starts up to 120 s late, and with 95 s left before the next. Each side's
sends and reads must finish within 90 s, so the after-move deadline ends at least 5 s before the
next slot. Before the first trigger the flow checks that no run has read the move yet, unless a
scheduled run has already recorded the expected regression, in which case it does not trigger. If
a run parks the move, or settles it with any other outcome, the flow fails at once with its state;
for a parked move that includes the time of its next attempt.

### PostHog feature flags (`lib/posthog-flags.ts`)

PostHog is on in one Skills cohort, **`campaign-installation-only`**, and off everywhere else.
The stack turns it on, never a flow. With `SKILLS_COHORT=campaign-installation-only` on the
Distributed stack (the Skills job sets it), `bin/e2e` adds `e2e/stack/docker-compose.posthog-e2e.yml`
and starts `posthog-flags` (`e2e/stack/posthog-flags/server.mjs`). That overlay:

- gives the cohort's `frontend` container `VITE_POSTHOG_KEY=phc_e2e_flags_mock` (a test key,
  not a PostHog key) and `VITE_POSTHOG_HOST=/ingest`, which `frontend/docker-entrypoint.sh`
  writes to `/config.js` (it writes each only when set) and `src/config-global.js` reads before
  the build's values;
- mounts `e2e/stack/posthog-flags/nginx-ingest.conf` into the container, where the server block
  of the production `frontend/nginx.conf` includes it (`include /tmp/futureagi-nginx/listen*.conf;`).
  Its `location ^~ /ingest/` passes the page's PostHog calls and scripts to the mock on the app's
  own origin, so the app's CSP, security headers and nginx config stay as they are.
  `/ingest/__e2e` answers 404: a page never reaches the mock's control API, which the test
  process uses on host `127.0.0.1:${E2E_POSTHOG_FLAGS_PORT:-28086}`.

On every other leg and cohort, and on Standalone, the frontend gets no PostHog key, so posthog-js
never starts, and the mock is not started. The mock stands in for PostHog for the real posthog-js
in the app: a flag request gets the flags a flow set, events are accepted and dropped, and nothing
is forwarded. State is in memory only; restarting the service clears it.

**Why this cohort.** Before the PostHog flows it ran one test, `SKILLS-E2E-053`
(`flows/skills/j5-driver-lifecycle.spec.ts`), on the Distributed stack, with no native client. Its
browser part only opens Skills → Contexts → Repository rollouts and takes screenshots; it asserts
on the API, Postgres, Git and the files on disk, never on the page's requests, console or flags.
The app reads two PostHog flags, and with no flag set both keep the values they have with PostHog
off: skill traces stay on (`VITE_SKILL_TRACES=on`), and `insightsHub` (the sidebar's Insights
entry) stays off until a flow sets it. Only an organization's explicit `skillTraces: false` turns
skill traces off, and the flows that set it (`SKILLS-E2E-152`, `SKILLS-E2E-153`,
`flows/skills/skill-traces-switch.spec.ts`) set it for their own worker's organization only. With
CI's two workers, a PostHog flow runs beside the others without lengthening the leg much. The
cohort's client step also prepares the skill-traces interpreters those flows seed with
(`e2e/stack/prepare-skill-clients.sh`).

**A PostHog flow** follows the journey rule (`.claude/skills/writing-e2e-flows/SKILL.md`): it signs
in through the sign-in page with `signInThroughPage` from `lib/page-sign-in` and reaches the
feature by clicking through the app, as a customer does: no deep-link `page.goto`, `route`,
`addInitScript` or `evaluate`. The helpers below only talk to the mock's control API from the
test process. List the flow's id under `campaign-installation-only` in
`e2e/scripts/skills-coverage.json`, so it runs in that cohort (once, with no retries) and in no
other leg.

```ts
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { lastFlagsRequest, resetFlags, setFlags, waitForFlags } from '../../lib/posthog-flags';

test('the hub follows its PostHog flag', async ({ page, actor }) => {
  const org = { organization: actor.organizationId };
  try {
    // Flags first, then the cursor, then the step that makes the page ask.
    await setFlags(org, { insightsHub: false });
    let seen = await lastFlagsRequest();
    await signInThroughPage(page, actor);
    expect((await waitForFlags(org, { after: seen })).flags).toEqual({ insightsHub: false });
    // ... the sidebar has no Insights entry

    await setFlags(org, { insightsHub: true });
    seen = await lastFlagsRequest();
    await page.reload();
    await waitForFlags(org, { after: seen });
    // ... click the sidebar's Insights entry; the hub opens
  } finally {
    await resetFlags(org);
  }
});
```

What a flow author needs to know:

- **Targets.** `setFlags(target, flags)` replaces one target's flags (`{}` removes them). A
  target is `{ organization }` or `'default'`; an organization's values win over the default.
  Prefer `{ organization: actor.organizationId }`: each worker's actor has its own organization,
  so it is isolated from the other workers (2 in CI, 3 locally). The default reaches every page
  on the cohort's stack, the sign-in page and `SKILLS-E2E-053`'s pages included, so use it only
  in a flow that runs alone, and reset it.
- **When a page sees a change.** posthog-js asks for flags when the page loads, when the
  signed-in user or organization changes (sign-in, sign-out, switching organization) and every
  5 minutes. Until the answer arrives it serves the flags it stored on the last one. So: set the
  flags, read `lastFlagsRequest()`, take the step that makes the page ask (sign in, reload, switch
  organization), then `waitForFlags(org, { after })`, then assert on the UI. The sign-in page asks
  as an anonymous visitor, with no organization; `waitForFlags` waits for a request that carries
  the organization, which the app sends once signed in. The worker's organization outlives one
  test, so always pass `after`.
- **Flags the app reads, in this cohort.** `insightsHub` (`sections/insights-hub/insightsHubFlag.js`)
  and `skillTraces` (`sections/skills/runtime/skillTracesFlag.js`). The Skills job sets
  `VITE_SKILL_TRACES=on` and leaves `VITE_INSIGHTS_HUB` unset, so here PostHog decides
  `insightsHub` (off until a flow sets it on). For `skillTraces`, PostHog answering `false` is
  the off switch and wins over the runtime setting; unset or `true`, the runtime `on` applies.
  With PostHog on, the hub waits up to 4 s for the organization's flags
  (`INSIGHTS_HUB_FLAG_WAIT_MS`). A page that makes a one-time choice from `skillTraces`, such
  as the tab a skill opens on, waits up to 4 s for the organization's answer before it chooses
  (`SKILL_TRACES_FLAG_WAIT_MS`); the flag itself follows each answer as it arrives.
- **Values.** `true`, `false`, or a variant name (a string). `false` is sent as a disabled
  flag, so it reads `false`; a flag nobody set is absent and reads `undefined`. No payloads.
- **Cleanup.** A flow resets every target it set, in `finally` or `test.afterEach`:
  `resetFlags(target)`. `resetFlags()` with no target clears everything, other flows' flags
  included.
- **Events.** posthog-js drops events in an automated browser (it checks the user agent and
  `navigator.webdriver`), so the mock receives few or none; it does not keep them. Flag
  requests are not affected.
- **Debugging.** `flagsState()` returns what the mock holds and its last 200 flag requests
  (distinct id, groups and the values sent; never person properties). Attach it when a flag
  assertion fails.
- **Running one locally.** The frontend has to read the key and host from `/config.js`
  (`src/config-global.js`) and its entrypoint has to write them (`frontend/docker-entrypoint.sh`);
  an older released `:latest` does neither. CI builds the frontend from the PR's code; locally,
  `bin/e2e build frontend`, then
  `FRONTEND_VERSION=e2e-local SKILLS_COHORT=campaign-installation-only VITE_INSIGHTS_HUB=off VITE_SKILL_TRACES=on bin/e2e up`
  and `bin/e2e test --grep <id>`. `bin/e2e build frontend` bakes both UI flags on, and the
  run-time `off` puts `insightsHub` back in PostHog's hands, as the CI image's build default does.
  On any other stack, attach mode included, pages have no `/ingest/` route and nothing starts the
  mock, so a PostHog flow fails there: `waitForFlags` times out, or the mock is unreachable.
- **SDK version.** The wire shapes are posthog-js 1.360.2's, under `/ingest`: `POST /flags/?v=2`
  with a form-encoded base64 body, an answer read from its `flags` map, remote config from
  `/array/<key>/config` or `/array/<key>/config.js`, and the web-vitals callbacks the app enables
  from `/static/web-vitals.js`; the mock serves both scripts. After a posthog-js upgrade,
  re-check them against `server.mjs`.

Unit test (also part of `yarn selftest`):

```bash
node --test e2e/scripts/posthog-flags.test.mjs
```

### Harness self-tests

`harness/` holds the tests of the harness itself — provisioning, the probe, OTLP seeding, and the
gateway→mock-LLM path. They run in CI alongside the flows and are the fastest way to tell "my flow
is wrong" from "the stack is wrong" after a boot:

```bash
bin/e2e test harness/
```

Local runs use 3 workers (4 or more concurrent browsers overwhelm the stack's single-Granian-worker
backend and the SPA never finishes booting); CI uses 2. Also available from `e2e/`: `yarn typecheck`
and `yarn selftest` (unit tests for the catalog, harness scripts, and round-3 Skills primitives).
The required CI `yarn catalog:check` step also runs `selftest`, discovering every
`scripts/**/*.test.mjs` and `harness/skills-r3/**/*.test.mjs` suite except the separate docs gate.
These are harness regressions, not complete product-journey or native qualification evidence.

Run tests on the assigned temporary cloud VM, not on a shared local host. The documentation suite
has a separate explicit gate because it requires the independently pinned docs repository:

```bash
CTXHUB_DOCS_ROOT=/absolute/pinned/docs-checkout yarn selftest:docs
```

Retain that checkout's commit/tree with the result. Missing docs fail this command; a passing
`selftest` alone does not establish documentation qualification.

---

## The flow catalog

`FLOWS.md` is the answer to "what is tested". It is generated and not committed: every PR that
added or moved a flow rewrote it, so any two flow PRs conflicted on it.

```bash
yarn catalog          # write FLOWS.md (gitignored) from the specs' annotations
yarn catalog:check    # validate the annotations and render the catalog into the CI job summary
```

`yarn catalog` lists the suite with a custom reporter, extracts every `@flow` test's annotation,
groups by area and renders id, title, goal, spec path, tags, user steps and backend checks. It
**fails** — rather than quietly emitting less — when a `@flow` test has no annotation, when a
required annotation field is missing or empty, when two flows share an id, or when the suite
contains no flows at all.

The listing runs with `E2E_INCLUDE_QUARANTINED=1` and `E2E_LIVE_LLM=1` on purpose: the catalog
describes which flows _exist_, so quarantining a flow or gating it behind a live LLM must never
delete it from the catalog. CI runs `yarn catalog:check` before booting the stack, so a bad
annotation fails fast. The check also fails when a flow id is not a quoted string literal or an
area is not an `area:` literal, because `yarn coverage` reads ids and areas from the spec text.

---

## Declaring coverage on a PR

Every PR states its E2E coverage in one line of the body — `E2E: new <ID>`, `E2E: updated <ID>`,
`E2E: covered-by <ID>`, or `E2E: exempt (<reason>)`. From `e2e/`, `yarn coverage` classifies your
branch against `origin/dev`, or against the PR's base branch with `--pr <n>`: it maps changed paths
to product areas, checks whether any existing flow pins an endpoint, route, table or selector you
touched, looks for new-surface signals (a new route, `paths.js` key, `urls.py` entry, views module,
page, collector handler, a migration surfaced by a serializer, or a `feat` title in an area that has
no flow yet), and tells you which line to write. Docs, CI, tests-only, and stack-shape changes are
exempt without a line. A behaviour change with no line is `needs-marker`; a `new` id must be declared by a
spec under `e2e/flows` and be absent at the merge base; a change that adds user-visible surface needs a new flow, so any other line on
it needs a reviewer to accept it.

`yarn coverage --pr <n>` reads the title, body and base from GitHub. Without a PR, supply the title
yourself — the `feat`-in-an-uncovered-area signal reads it, and nothing else provides it:

```bash
yarn coverage --base origin/<base> --title "<branch or PR title>" --body <file>
```

---

## Quarantine and the flake policy

**One retry in CI, and it is reported.** CI re-runs a failed test once (`retries: 1` when `CI` is
set; local runs and `E2E_LIVE_LLM=1` runs keep `retries: 0`). A flow that passes only on the second
attempt is telling you something true about the product, so the retry does not hide it: each
stack's report job lists every test that passed on retry in its step summary, as a warning, and in
the `flaky` list of `shard-parity.json` (artifact `e2e-merged-results-<stack>`). A spec that keeps
showing up there is quarantined with a ticket and an owner. Suites whose receipts require one pass
on the first attempt, or that call paid models (Error Feed, the Skills cohorts and journeys, the
native Skills run, host-update fallibility), pass `--retries=0`.

Quarantine lives in `e2e/.quarantine.json`, a flat array whose entry shape matches the backend's
`futureagi/.test_quarantine.json`:

```json
[
  {
    "id": "OBS-E2E-002",
    "reason": "filter panel option list occasionally renders after the response settles",
    "owner": "@your-handle",
    "issue": "TH-1234",
    "added": "2026-08-25",
    "expires": "2026-10-09"
  }
]
```

- `id` is matched as a **substring of the composed test title**, so use the flow id.
- Keep `expires` within **45 days** of `added` — the standing rule, matching the backend's
  quarantine file; the loader does not enforce the cap, it only stops applying an entry once the
  date has passed, at which point the spec runs again and fails loudly. Quarantine is a countdown,
  not a parking space.
- The loader **fails open**: if the file is missing or unparseable it warns and quarantines nothing,
  because a broken JSON file must not be able to silently disable the suite.
- **Check the spec's recent history before adding an entry.** A flow that failed last week may
  have been fixed since; an entry for a flow that passes only removes coverage. Count failures on
  unrelated changes only: a flow that fails on the branch that is changing it is not flaky.
- Quarantine works the same in every shard, and the shard parity check leaves quarantined flows
  out of both the listing and the results.

Two escape hatches, both environment variables read by `lib/quarantine.ts`:

```bash
E2E_INCLUDE_QUARANTINED=1 bin/e2e test   # run quarantined flows too (verifying a fix)
E2E_LIVE_LLM=1 bin/e2e test --grep @live-llm   # run flows that need a real provider
```

`@live-llm` flows are excluded from every ordinary run — the stack's LLM is the deterministic mock.
Both exclusions are produced by the single `grepInvertPattern()` function feeding the config's
`grepInvert`, deliberately: Playwright's CLI `--grep-invert` _replaces_ the config value entirely, so
passing the live-LLM filter on the command line would silently un-quarantine everything.

---

## CI

`.github/workflows/e2e-ci.yml` runs on PRs to and pushes on `dev`/`main`, plus merge queue entries.
The suite runs as eight Distributed and six Standalone shards (see [Shards](#shards) below). On a pull
request each shard builds the images from the PR's code (tagged `:e2e-ci`) with the registry layer cache.
On merge groups, pushes, the nightly run and dispatches, the `e2e-images` jobs build each image once
and every shard loads it from the run's artifacts (`.github/scripts/e2e_images.py`); a shard that
cannot load one builds its images itself and says so in one log line. `e2e-images` builds the images
every shard runs (the services and the backends); `e2e-images-frontend` builds the single shared
frontend image (runtime container env configures `VITE_*` flags), so backend-only legs like
`error-feed-db-control` do not wait for it. Each shard then boots its own stack with
`bin/e2e up` and runs its share of the spec files with `bin/e2e test`; on failure it dumps
`bin/e2e ps` and the last 200 log lines and uploads its own Playwright report. A `report` job then
merges every shard's results into the one Playwright HTML report (7-day retention) and proves that
the shards together ran the whole suite. The `E2E Tests Pass` gate fails closed unless every
dependency, the report job included, succeeded or was legitimately skipped.

**Manual image handoff proof** ([workflow](../.github/workflows/e2e-image-handoff-proof.yml)).
On a manual dispatch, one runner builds the final wrapped standard backend. Two clean runners
independently download that same artifact by ID, verify the ZIP and OCI archive, and run a
network-isolated one-shot from the verified tag. Compare both `handoff-receipt-*` files: the
candidate, donor attempt, artifact ID, manifest, config and ordered diff IDs must match; each
container's `container_image` must equal the donor config. The receipts record compressed and
uncompressed bytes; use the Actions step timings for build, export/upload and download/import.
The image expires after one day; receipts last 14 days. This proves transport, not application
coverage or queue speed. No required workflow consumes it.

After the Playwright suite, the last shard runs the SDK live suites from
[futureagi-sdk](https://github.com/future-agi/futureagi-sdk) against the stack it booted, on every
PR and push: `python/tests/platform` calls every operation of the generated Python client and
`src/platform/__tests__/live.test.ts` covers the TypeScript transport, so a backend change that
breaks the SDKs fails here before it ships. The SDK checkout is the branch named like the PR's
branch when the SDK repository has one, else the base branch (`dev` or `main`); a manual run can
name any ref with the `sdk-ref` input. The account comes from `sdkgen/local_api_key.py --signup`
(signup, token, user-info, keys — the same calls as `lib/provisioning.ts`). The suites take about a
minute; they are skipped only when the stack never booted.

The Python suite asserts each operation's route, status and, for refusals, the exact response
body, including the Epoch, evidence-import and Debug failures operations (MCP group `epoch`). A PR
that changes one of those, or removes an operation the SDK calls, fails here against SDK `dev`.
Push an SDK branch with the same name as this PR's branch that updates the SDK to match; this job
then runs that branch instead. The SDK branch's own CI pairs with this PR's branch by the same name
and checks the SDK's contract and MCP descriptions against it.

The same job runs the suite against the Standalone stack as a nightly schedule and on demand (run
the workflow by hand with `stack: standalone`). A pull request that carries the `e2e-standalone`
label runs it next to the Distributed leg, and `E2E Tests Pass` waits for both. A pull request run
reads the labels the PR carries when it starts, so a label added together with the PR
(`gh pr create --label e2e-standalone`, which GitHub delivers after `opened`) counts. A label added
later takes effect on the next push: adding a label starts no run, on purpose (see below). Only
E2E CI reads `e2e-standalone` this way (Backend CI and Update CI pass the event's `e2e-standalone`
to the planner, whose E2E fields they do not use); if the read fails, the labels the run's event
carried stand, with a warning. The read can add the Standalone leg, never drop it. The
Standalone leg builds the four component images with the layer cache, assembles the app image with
`bin/e2e build standalone-app`, and boots with `E2E_STACK=standalone`.
The `upgrade` job in `.github/workflows/standalone-ci.yml` runs weekly, on demand, and on a pull
request labelled `upgrade-check` (read from the run's event only, unlike `e2e-standalone`: a label
added with `gh pr create --label` does not count, so add the label, then push). It installs v1.41.1
with its own `./bin/install` and sends a trace. Then it re-runs `./bin/install` at the head commit
and checks four things: the install stays on the Distributed setup
(`COMPOSE_FILE=docker-compose.distributed.yml` in `.env`), its backend, worker, frontend and gateway
run the head commit's `:local` images, the first account still signs in, and the trace is still
there.

### Merge-queue runners

In `future-agi/future-agi`, `BACKEND_QUEUE_RUNNER=blacksmith` can move merge-group jobs in Backend CI,
its queue wrapper, E2E CI and Python types to `blacksmith-4vcpu-ubuntu-2404`, including planning,
collection and the required checks. PR, push, scheduled and manual runs keep their previous runners.

**Jobs moved by this switch stay hosted for fork-origin candidates.** Backend CI, E2E CI and Python
types each first run a small GitHub-hosted `queue-pool` job (`.github/scripts/merge_group_forks.py`);
the queue wrapper reads Backend CI's answer through that workflow's `pool` output. The check walks the
candidate's first-parent merge commits back to where it leaves the target branch, so entries ahead of
it in a cumulative candidate count too, and maps each commit to its pull request, newest first. Moved
jobs select the 4-vCPU label only when it answers `blacksmith`: every pull request's head repository is
this repository. A fork, a deleted head repository, a commit it cannot map, more entries than its cap,
an API error, a rate limit or a timeout answers `hosted`, and it stops at the first such member. The
script comes from the landed target branch (`base_ref`), not from the candidate or `base_sha`, which
under HEADGREEN can be an unlanded entry ahead. Its steps continue on error, so a failed checkout or
check also answers hosted. The job continues on error too, so a lost runner or the job's 5-minute
timeout leaves no answer (hosted) without failing the workflow or a required check. Without
the opt-in it is skipped and every label stays hosted. Checkout credentials, the `setup-uv` and Yarn
caches and the backend apt key follow the same answer, so a candidate answered `hosted` keeps the
labels, credentials and caches it would have without the opt-in. The candidate's workflow files still decide which jobs read that answer,
so a change to them needs code-owner review; see the go/no-go list in
[the merge-queue pilot](../.github/merge-queue/README.md) before setting the variable.

Each opted-in merge group makes three `queue-pool` runs, each at most one comparison plus one lookup
per member (fewer when a fork is found), against the repository's shared `GITHUB_TOKEN` request budget.
Measure `X-RateLimit-Remaining` on a canary before enabling the variable on a busy queue.

`blacksmith-overflow` backend shards need both a saturated hosted queue and a `blacksmith` answer from
`queue-pool`. `queue-pool` runs only under `blacksmith`, so under `blacksmith-overflow` the shards stay
hosted.

Not covered by the fork check (follow-up open; this conflicts with the merge-queue rule that fork-origin
code never receives paid runners): the registered Skills journeys worker runs on hosted `ubuntu-24.04`
by default; only a `SKILLS_JOURNEY_RUNNER` variable equal to `blacksmith` (any case) moves it to
`blacksmith-8vcpu-ubuntu-2404`, in every merge group, whatever `BACKEND_QUEUE_RUNNER` says.

These stay on their hosted labels:

- Fresh migrate and Extended overlay: their checkout references a private token (Extended overlay is
  also skipped on merge groups).
- The ordinary E2E shards, the Skills cohorts, the campaign executor and Error Feed: they move Docker's
  data root before building, and that has not been verified on the 4-vCPU disk layout. They stay hosted
  until a trusted disk canary passes.

If the 4-vCPU pool is unavailable, an authorized operator can unset the variable, then dequeue and
re-enqueue affected entries to schedule those jobs on GitHub-hosted runners. Changing the variable does
not move already queued jobs; do not cancel `merge_group` runs by hand.

### Shards

`E2E_SHARD=k/N` makes `bin/e2e test` run one of `N` shares of the spec files. CI sets it per matrix
leg (`E2E_SHARDS` in the workflow, currently 8 for Distributed; `E2E_STANDALONE_SHARDS`, currently 6
for Standalone); it works locally too:

```bash
E2E_SHARD=2/6 bin/e2e test     # the second of six shares
```

The split balances **measured time**, not test count (`lib/shard.ts`). Playwright's own `--shard`
splits by count in file order. Most tests here are harness tests that take almost no time, so
`--shard=1/4` would keep nearly every flow, and nearly all of the run time, in the first shard.
The plan gives each spec file its recorded time from `e2e/.test-durations.json`, places the longest
files first, each into the least loaded shard, and is a pure function of the checkout: every shard
of a run computes the same split, and a re-run repeats it. A spec without a recorded time (a new
flow) counts as the median file, so it runs at once. One very long flow fills a shard by itself;
no number of shards makes a run shorter than its longest flow.

What sets the shard count: every shard pays a fixed cost before its first test (image build, pulls,
and the stack boot, most of which is the database migrate). Measured on the standard GitHub
runners in November 2026:

- Unsharded, the suite took about 90 minutes.
- With four shards a shard took 36 to 48 minutes, because one flow waited out a 30-minute product
  default.
- That flow now gives its own project a five-minute settle (`lib/metric-settle.ts`). It asserts
  that the value is reported as not final while the conversations are open, and that its own poll
  first observes the final value no earlier than five minutes after their last arrival, less 5
  seconds of clock tolerance. That is an observation time, not the publication time, which the
  API does not return. A backend unit test pins the 30-minute default.
- With six shards a shard takes about 20 to 30 minutes, 11 to 15 of them fixed cost (the boot
  alone varied from 7 to 11), and `E2E Tests Pass` reports a little over 30 minutes after the push.
- On three queue runs (27 November) the six Distributed suite steps took 700 to 1,170 s, because
  the durations file was 2,400 s short of the measured suite. With refreshed durations the plan puts
  about 1,380 test-seconds on each of eight Distributed shards. Standalone legs finished 5 to 10
  minutes before Distributed, so Standalone stays at six.

**Parity is a gate, not an assumption.** The `report` job lists the suite without `E2E_SHARD` and
compares that with the merged results (`scripts/shard-report.mjs parity`). It fails when a listed
test has no result in any shard, ran in two shards, never started, or when a shard reported a test
the listing does not have. Quarantined and `@live-llm` flows are out of both sides.

**Run-time skips.** A test the listing expects to pass but that skips itself while it runs fails
the gate when the repository variable `E2E_ENFORCE_RUNTIME_SKIPS` is `true`, unless
`.runtime-skips.json` lists its flow id for that stack: `{ "id": "OBS-E2E-031", "stack":
"distributed" | "standalone", "reason": "...", "issue": "<ticket>", "owner": "...", "expires":
"YYYY-MM-DD" }`. The id must equal the id in the test's flow annotation; a title match is not
enough. An entry that is not by design names the ticket that removes it, an owner, and an expiry
at most 45 days ahead; after that date it no longer allows the skip. Each listed skip gets a
warning on the run, and an entry whose test ran and passed is reported as out of date. Expiry is
judged on the run's date, so re-running only the report job cannot change its verdict. Today the
list is empty: OBS-E2E-031 and OBS-E2E-032 (TH-10597), whose churn guard once measured no DOM
mutations in CI, now run and pass on both stacks.

The backend has a stricter rule for its own skips in `futureagi/.ci/runtime-skips.json`
(`BACKEND_ENFORCE_RUNTIME_SKIPS`). Each rule names the exact test files it covers, each with the
number of tests measured to skip there, optionally the exact node ids it is limited to, an
anchored reason, the ticket that removes it, an owner
and an expiry at most 45 days after the run date; there is no by-design exemption. A skip is
allowed only for a listed file and a matching reason, for the test path the independent inventory
recorded, and only up to that file's measured count. An enforced run fails on an unexpected skip
and on a rule problem: an expired rule that still matches, and, judged on the whole run and only
when its evidence is complete, a file over its count or a rule file the run scheduled that matched
nothing. A rule can be limited to oss runs (`"runs": "oss"`: a fork pull request or a merge group,
without the private package) or internal runs (`"runs": "internal"`).

A skip that depends on data other tests leave behind cannot have an exact count. Its rule says why
in `"varies"`, and each of its files maps to the number of tests the inventory collects there: an
upper bound, checked against the inventory on every complete run, and matching nothing is no
problem. Exact counts stay the default, and no rule varies today. The last one, for
`tracer/tests/test_hourly_aggregate_state_route_live_ch.py`, went once its tests ran against the
CI ClickHouse sidecar, which they seed themselves.

Work that needs to run once per stack runs on the **last** shard: the flow catalog check and the
SDK live suites. The last shard, because the longest spec file always goes to shard 1. That shard
uploads a record of those steps' outcomes, and the `report` job fails without a record that says
all of them passed, so they cannot be skipped on every shard unseen. A manual run with
`host_update_fallibility` stays unsharded.

`E2E Tests Pass` passes in two cases only: every shard and the `report` job succeeded, or the
`changes` job found nothing that needs the suite. A skipped `report` job does not pass.

**Draft pull requests.** A draft's runs of Backend CI and E2E CI (and of Frontend Develop,
Standalone install CI and Update CI) skip the heavy jobs: shards, legs, builds, installs and
rehearsals. So do the Update rehearsal milestones, the Update real boot smoke, Helm chart CI's
kind installs, Frontend image CI, Model serving CI and the Collector tests (none of them
required). Lint, contracts and the planning jobs still run. Update CI's Real rehearsals are
skipped by the `changes` job's decision (`scripts/update-rehearsal-decision.sh`), not by a
condition of their own: on a draft into any base but `main` it runs neither unless the
`update-rehearsal` label is set, and a draft into `main` is judged as before. AgentCC Gateway CI
is deliberately not gated: its one job also runs the generated-contract check, which must keep
running on drafts.

On a draft, the required aggregators `Backend Tests Pass` and `E2E Tests Pass` (and
`Frontend Develop Pass`) report red with a "Draft pull request" error. This is by design, not a
failure to fix: on every attempt of a draft's run, into any base, the gate runs and fails rather
than skips. Its check sits on the head commit, which another pull request can share, and GitHub
counts a skipped required check as passing; a failing one blocks every pull request on that head
instead. GitHub itself refuses to merge a draft pull request or add it to the merge queue, so for
the draft itself the red check costs nothing while it stays a draft. It can cost a ready pull
request that shares the draft's head commit (one branch opened into two bases, or two branches at
the same commit): the draft's red gate can block that ready pull request. Re-running the red
check does not help, because it re-runs the draft's run, which fails again by design. To recover,
mark the draft ready for review; the ready pull request then passes on the draft's new full run,
which tested the draft's base. For two branches at the same commit, a new commit on the ready
pull request's own branch also separates the heads. Marking the pull request ready for review
(`ready_for_review`) starts a full run, which becomes the newest suite for the head commit and
supersedes the draft's red result. It cancels a draft's run still in progress, or, in the
workflows that cancel only on a push (milestones, boot smoke, Collector), waits for it. Until it
reports, the draft's failed gate is the head's result, so nothing merges early. A ready flip made
with the workflow token starts no run; push to start one. Merge-group, push, scheduled and manual
runs are unchanged. `e2e/scripts/draft-skip.test.mjs` pins which jobs a draft skips, that the
gates fail on a draft and the AgentCC Gateway CI decision.

**Why edits and labels start no run.** Backend CI, Python lint and E2E CI start only on `opened`,
`synchronize` and `reopened` (Backend CI and E2E CI also on `ready_for_review`, above). A run for
any other activity type becomes the workflow's newest
suite for the head commit. GitHub then ignores the required check of the older, real suite, so the
merge queue refuses the PR, although the real run is green. Blacksmith edits every new PR's body
about 4 s after it opens, which is how #4332 (green run 45070958943, then skipped run 45070969031)
and #4001 were refused. This is not documented by GitHub, and `gh pr checks --required` cannot
show it, because it still lists the older green runs. A retarget therefore starts no run of these
workflows either. The merge queue re-tests every merge into dev. For a retarget, **Retarget proof**
(`.github/workflows/retarget-proof.yml`) first checks that GitHub delivered the retarget with a
merge of the head onto the new base's current tip. GitHub often sends a retarget, its automatic
ones included, with the merge from before it; then that check fails and nothing else runs, and a
push lets the pull request's own runs test the new base. Otherwise it calls
Backend CI and E2E CI on that merge. Their jobs appear as `retarget-backend / …` and
`retarget-e2e / …`, never under a required name, and they never share or cancel the pull request's
own runs. Like a merge group, its backend leg runs without the private package: no secrets are
forwarded. A Backend CI or E2E CI run on a pull request whose suite was selected, ran and passed
records the merge candidate it tested (artifact `ci-candidate-<kind>-attempt-<n>`). The **"CI ran
on this base"** check (`.github/workflows/ci-base-gate.yml`, not required) passes for a
retargeted pull request into main only when both a Backend CI and an E2E CI run recorded this pull
request, this head, this base and its current tip, and the tree of GitHub's current merge
candidate. It re-reads all of that, and fails closed when anything is missing, skipped, from
another pull request or stale. A green verdict is **proved against the base tip at its last run**,
not at merge time: the base can move after it. A receipt is written by the producing run's own
workflow, which for a pull request comes from that pull request's merge commit, so this check has
the same trust as the required checks. If `CI_SCOPE_MODE` ever narrows the suites, a retargeted
pull request whose suite was not selected records no receipt and stays red into main. A draft's
runs record no receipt either, so for a pull request retargeted into main while it was a draft this
check is red; it also starts on `ready_for_review`, and then waits for the full runs that marking
it ready starts, as it does after a push. Until the repository owner makes it required on main,
push a commit after a retarget into main if it is red. Update CI is not required and still starts on edits and labels (`update-rehearsal` starts the
Real rehearsals).

To rebalance after flows were added or got slower, download the `e2e-merged-results-distributed`
artifact of a green run and regenerate the recorded times:

```bash
node scripts/shard-report.mjs durations --merged merged-report.json   # rewrites .test-durations.json
```

### Why the E2E stack still migrates from zero

Backend CI restores a cached dump of a migrated database in its pytest shards
(`futureagi/.ci/db_dump.py`). The E2E stacks do not, on purpose. The stack's Postgres also holds
Temporal's own tables, and a migration registers Temporal search attributes while it runs. A
restored database would skip that registration, or carry another job's Temporal state. Every
shard therefore boots the way an install does: `manage.py migrate` on an empty database.

---

## Host update assertion fallibility (opt-in CI tool)

`scripts/host-update-fallibility.mjs` proves the existing **SET-E2E-002** assertions can fail.
It does not add a flow, change its five `backendChecks`, boot a stack, or qualify the host updater's
apply/rollback lifecycle. Authoring or unit-testing this driver is **not** a real fallibility proof.
Only a retained `proof-report.json` with `qualified: true`, its real child reports, and the restored
final green establish that proof.

After the branch has been reviewed and pushed, a separately authorized operator can request it:

```bash
gh workflow run e2e-ci.yml --repo future-agi/future-agi --ref <reviewed-branch> \
  -f stack=distributed -f host_update_fallibility=true
```

The boolean defaults to `false`. Enabling it with any other stack fails in `changes`, before
builds. The workflow still runs the **unchanged normal suite first**; only a successful distributed
manual dispatch can then run the proof. PR/push/schedule behavior, dispatch's default `standalone`,
`bin/e2e`'s default distributed stack, permissions and push-only cache publication are unchanged.
The driver itself refuses non-opted-in/non-dispatch/non-CI execution, another checkout, quarantine
or live-provider overrides, and debug/extra-reporter overrides. It accepts only `--output-dir` with
a new absolute directory outside the checkout and public status directory; there is no arbitrary
command, spec, grep, retry or timeout passthrough.

The sequence is serial: original green, **six mutants covering five checks**, exact-byte restoration,
original green again. Every mutant starts from the same SHA256-pinned source, temporarily written
at the original spec path so relative fixtures/contracts still resolve. All anchors are checked
for uniqueness before edits. The spec's annotation, `@flow`, seeding, authentication, 240s timeout
and ordinary `UI_READY=60s` remain unchanged.

| Check | One-sided perturbation                                             | Required failure evidence                                                                                            |
| ----- | ------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------- |
| 1     | First API candidate expectation A → B; seed stays A                | Expected minted B / received minted A at that assertion                                                              |
| 2     | Only first available-version UI expected array A → B               | Exact locator and expected B / displayed A array diff; only this mutant expect uses 1s, below its unchanged 60s step |
| 3     | Second API candidate expectation B → A; atomic replacement stays B | Expected minted A / received minted B after replacement                                                              |
| 4     | Omit owned report deletion; keep `ownsStatus=true`                 | Unchanged unavailable API expectation rejects available snapshot B; original `finally` still cleans its own file     |
| 5a    | Only POST's expected status 405 → 200                              | POST expected 200 / received 405                                                                                     |
| 5b    | Anonymous GET's expected status 401 → 200                          | Expected 200 / received 401, after unchanged method checks                                                           |

Each child invokes the installed Playwright CLI on only the original file, with one worker,
zero retries, one repetition, `--forbid-only`, the existing config and JSON-only reporting. It
never replaces the config's quarantine filter. JSON, stdout/stderr, seed attachment, source copy,
trace/screenshot attachments and a plain expected-failure summary live in distinct per-run
subdirectories. The separately named `host-update-fallibility-distributed` artifact retains these
and the machine-readable source/output hashes and runtime versions for seven days. It never writes
expected mutant failures into the ordinary `playwright-report`, blob report or `test-results`.

A child has a **360s deadline**. The eight-run sequence has a **20-minute aggregate cap**, not eight
independent six-minute allowances: each launch gets the lesser of 360s and the remaining aggregate
budget. At either deadline the process group receives TERM then KILL (5s + at most 2s grace), the
proof stops unqualified, and source restoration/evidence writing run in `finally`. The CI step's
22-minute limit leaves headroom for that cleanup; the existing job limit is unchanged. The driver
handles SIGINT/SIGTERM the same way; SIGKILL or runner loss cannot execute JavaScript cleanup, so the
private original backup is retained and no proof is valid without its restoration hash and final
green. It refuses concurrent source edits rather than overwriting them.

A nonzero child exit alone is **never** evidence. The parser requires precisely the original test,
retry zero, matching flow annotation, seed A/B identities, the intended source assertion and step,
concrete expected/received values, and no global, earlier-stage or teardown errors. Missing or
malformed JSON, skips, flakes, retries, launch/connection/step/test deadlines, an absent page, and
failure at any other assertion all stop the sequence. The script only inspects the public status
slot: it never removes an existing report, flow lock or temporary, and never clears state after a
crash to force a later pass. Only the original flow owns report cleanup.

Offline validation (no Docker or browser) is included in `yarn selftest` through
`scripts/host-update-fallibility.test.mjs`. Unit test doubles are explicitly labelled and can never
produce `qualified: true`; real CI proof still must be run and reviewed separately.

---

## Troubleshooting

**The first boot takes forever.** It does: about 8–9 minutes cold, of which roughly 6.5 are the
backend's first-run migrations before `/health/` answers. `backend not healthy in 600s` means it
took longer still — check `bin/e2e logs backend` for a migration error before assuming a hang.

**`CH spans table missing — boot-hook schema apply failed`.** The backend came up but its ClickHouse
schema did not apply; the boot hook logs and continues, so this check is the only thing that catches
it. `bin/e2e logs backend | grep -i clickhouse` usually shows the reason. A `down -v` and a fresh
`up` is the reliable repair.

**`peerdb-init exited 0 but reported errors (CDC mirrors missing)`.** The mirror setup script is
fail-open — it prints failures and exits 0 anyway — so `bin/e2e` reads its log and fails closed. Any
mirror that failed means a CDC-fed surface (eval results, annotation scores) will be permanently
empty for that boot, which would show up as an unexplained eval-flow timeout later. The usual cause
is that the backend's migrations had not created the tables yet, so running `bin/e2e up` again once
`/health/` answers is the fix — it force-recreates `peerdb-init` and re-checks its log.

**`WARN: known schema-drift mirrors failed (ticketed)`.** Expected, and not fatal. The ClickHouse
destination DDL for `model_hub_score` and `simulate_agent_definition` is behind the Postgres models,
so those two mirrors cannot be created on a fresh stack. They are listed in `KNOWN_DRIFTED_MIRRORS`
in `bin/e2e`; shrink that list to nothing when the DDL is fixed. Any _other_ mirror error fails the
boot.

**Port already allocated.** Something else holds one of the ports above — most often a second E2E
stack, or a dev PeerDB on 9900 (ours is 29900). `bin/e2e ps` shows what this project has;
`docker ps` shows the rest. The ports are deliberately disjoint from dev defaults and from
`futureagi-test`, so a collision is almost always another copy of this stack.

**A flow fails and you want to see why.** Playwright keeps a trace and a screenshot for every failed
test under `e2e/test-results/<test-name>/` (`trace.zip` — open it with
`npx playwright show-trace <path>`), and the HTML report under `e2e/playwright-report/`, which
`bin/e2e report` opens. Both directories are gitignored. A flow can also attach its seeded fixture
data to the report — `OBS-E2E-001` attaches the trace and span ids it sent, so you can query the
same rows by hand afterwards; do the same in new flows whose failure would otherwise be unreadable.

**Timeouts in the eval flow specifically.** That flow waits on CDC. If the mirrors did not get
created (see above) it can never pass; if they did, check `bin/e2e logs peerdb-flow-worker`.

**A flow times out in a full-suite run but passes on its own.** Parallel workers share one small
stack, and on a loaded laptop the same UI step that takes 15 s alone can take a minute — enough for
a CDC-sized budget to run out. Confirm by re-running the flow by itself
(`bin/e2e test flows/evals/ --workers=1`); if it passes there, you are looking at local contention,
not a product regression. That is a reason to run fewer workers locally, never a reason to add a
retry.

**Every sign-in fails with `LOGIN_IP_BLOCKED`.** After ten failed sign-ins from one address within an hour
(`MAX_LOGIN_ATTEMPTS_PER_HOUR`), the next sign-in from it sets the cache key `blocked_ip_<ip>`, and
the backend refuses sign-ins and sign-ups from that address for an hour. It stops the API
logins in `provisionActor` too, so every flow fails at setup. On a long-lived stack the usual cause
is running `harness/page-sign-in.spec.ts` over and over: its wrong-password test is one failed
sign-in per run (see the comment beside it). Wait out the hour or start a fresh stack. CI is not
affected: each run boots its own stack.

**Everything is strange after a product change.** Inspect the failing service's
logs and the source/image versions first. Keep retained fixtures, Kafka offsets
and failed-bootstrap state for diagnosis; do not wipe volumes as a retry strategy.

---

## Known product issues that affect E2E

Building and live-verifying this stack surfaced several product-side defects. None are caused by the
E2E setup; each is worked around here so the suite can run, and each needs its own fix. The full
list with evidence lives in
[`../../internal-docs/e2e-testing-setup/05-findings-log.md`](../../internal-docs/e2e-testing-setup/05-findings-log.md).

- The current root startup graph replaces the old shell/log-inspection workaround:
  PG migrations and native ClickHouse initialization precede PeerDB setup, then
  CDC readiness gates the backend/workers. The new setup does not create the
  retired PG span mirror. The harness no longer force-recreates mirror jobs or
  accepts `model_hub_score`/`simulate_agent_definition` failures as warnings.
  Source columns are owned by PeerDB and checked against PostgreSQL metadata;
  existing incompatible destinations stop startup instead of being overwritten.
  Qualify both fresh and retained installations using the updated images before
  treating this source/configuration change as a successful runtime release.
- **Unfiltered eval graphs read a table the drop flag removes** (`eval_metrics_hourly`), so they are
  likely to 500 on any local or OSS stack. **Flows must not assert on unfiltered eval graphs.**
- **The backend `:latest` image is ~15 GB uncompressed** (CUDA/NVIDIA wheels the OSS backend never
  uses on CPU hosts) — this is most of the cold-boot and CI disk cost.

Two measured behaviours worth knowing, which are not defects but shaped the harness: PG→ClickHouse
CDC lag is about 20.7 s end to end, roughly twice the mirror's 10 s sync interval; and no shipped
eval template can complete against a deterministic mock LLM, because every one of them requires the
judge model to compose its own JSON — which is why `EVAL-E2E-001` authors its own judge template.

---

## Reference

- Flow catalog (generated, not committed): `yarn catalog` writes `FLOWS.md`
- Agent skills: `.agents/skills/writing-e2e-flows`, `.agents/skills/reviewing-prs` (Claude Code reads
  them through `.claude/skills/` symlinks). To use `reviewing-prs` in another repo, link it into your
  home skill directories — **run this from the future-agi repo root**, because `$PWD` is what makes
  the link absolute, and `ln -s` exits 0 while creating a dangling link from anywhere else:

  ```bash
  mkdir -p ~/.agents/skills ~/.claude/skills
  ln -s "$PWD"/.agents/skills/reviewing-prs ~/.agents/skills/reviewing-prs
  ln -s "$PWD"/.agents/skills/reviewing-prs ~/.claude/skills/reviewing-prs
  ```

- Repo-wide testing overview: [`../TESTING.md`](../TESTING.md)
- Frontend test conventions: [`../frontend/TESTING.md`](../frontend/TESTING.md)
- Architecture spec and decision record:
  [`../../internal-docs/e2e-testing-setup/02-architecture.md`](../../internal-docs/e2e-testing-setup/02-architecture.md)

### Standalone native and managed-model qualifications

Ordinary standalone E2E and F10 use the managed-mock topology. It retains the
internal executor link required by the existing canary tests; the app has no
interface on the Skills native network. Native drivers (not F6) require the
explicit `native` topology and prepared native runtime inputs (including the
retained-CI fixture); do not treat a managed-mock run as native evidence. On the
isolated test VM, with `E2E_STACK=standalone` and `DOCKER_CONTEXT=default`:

```sh
E2E_STANDALONE_NETWORK=managed-mock bin/e2e up
E2E_STANDALONE_NETWORK=managed-mock bin/e2e test flows/skills/skill-traces.spec.ts -g 'SKILLS-E2E-110'
E2E_STANDALONE_NETWORK=native bin/e2e up  # only with the complete native fixture set
```

Run the two topologies sequentially. Neither mode grants native guests an external network.

`stack/native-runtime/ci_dataset.json` is **synthetic test data**, not an export
from customer CI. It supplies three order inputs (refund, dispute and shipping).
The retained pipeline checks its expected actions against the separate business
ledger; Hub's assertions are not generated by that pipeline. The native image
copies the JSON, and its bytes participate in the measured image identity.
To regenerate it, from `e2e/stack/native-runtime` run
`python3 -I generate_ci_dataset.py > ci_dataset.json`.

On a dedicated Linux CI worker with the source-built standalone images, harness
and Chromium installed, provide the four pairing variables below, then run:

```sh
e2e/stack/run-skills-native-ci.sh "$PAIR_DIR" "$RUNNER_TEMP/native-venvs"
```

The script verifies the fixture and packages, builds the guest, boots the native
stack and runs 021, 022 and 108 with one worker and zero retries. Mock Google uses the
checkout's backend image tag. In 022 the repaired candidate must also pass the
retained application's three independent ledger checks. In 108 a real SDK load
before the job proves ingestion; a second load after both cells finish must be
visible in ClickHouse before inspecting the bounded job window for native links. It leaves the stack up for diagnostics;
clean up the isolated worker with `E2E_STACK=standalone E2E_STANDALONE_NETWORK=native bin/e2e down -v`.
This is synthetic container evidence, not E2B qualification.

### Skills packages in required CI

`skill-packages` resolves branches **independently** in the public `futureagi-sdk`
and `traceAI` repositories. It takes the first branch that exists, not the first
one that builds:

| Product event                           | Branches in priority order                |
| --------------------------------------- | ----------------------------------------- |
| Pull request                            | PR head name, PR base name, `dev`, `main` |
| release-please pull request into `main` | `release/dev-<sha9>` only                 |
| Merge queue                             | Target branch, `dev`, `main`              |
| Push, dispatch or schedule              | Checked-out branch name, `dev`, `main`    |

Feature branches pair by **the same name** when it exists in a package repo. An
unpaired product PR targeting `dev` tests against SDK `dev`, the version that
ships with it: Skills cases on `dev` require Skills support merged into SDK
`dev`. For a PR targeting `main`, SDK `main` takes precedence over `dev`.
A missing branch in one package repo does not change the choice in the other.

A `release-please--*` name is never a candidate: every package repo has its own
pending release branch of that name. A release-please pull request into `main`
pairs both package repos, and the SDK live suites, only with the release train's
pointer `release/dev-<sha9>` for the release on main's tip
(`.github/scripts/release-pointer.py`). It fails if main's tip is not a train
merge (a hotfix or an earlier release-please merge) or if a repo lacks the pointer.
A resolution or build failure fails the producer; it does not try an older SDK
or skip cases. The dispatch input `sdk-ref` selects a separate live suite and
does not override the Skills pair.

**What gets built.** CI checks out both resolved full SHAs. The SDK's committed
contract snapshot decides how it is synced against the tested product commit
(including PR merge and merge-queue commits):

- **Scoped sync (`x-contract-sources`):** `sdkgen/contracts/swagger.json`
  records, per scope (SQL, Epoch, Skills), the product commit and the OpenAPI,
  MCP manifest and `tools.yaml` hashes it was synced from, plus `other`: the
  SDK baseline (`sdk_commit`, `slice_sha256`, `openapi_sha256`) for everything
  outside those scopes. From the SDK checkout, CI reads `baseline` from the
  committed `x-contract-sources.other.sdk_commit` (never a pin) and runs
  `python3 -EBs sdkgen/sync_scoped_contract.py "$GITHUB_WORKSPACE" "$GITHUB_SHA" "$baseline"`,
  then `sdkgen/generate.py --only python typescript`, the same with `--check`,
  and `sdkgen/check_skills_baseline.py`. The recorded scopes must match the
  product commit, the SQL tools must match the SDK catalog, and the baseline
  slice must match its recorded digest. Partial or mixed (legacy plus scoped)
  provenance fails the build.
- **Legacy layouts** (`--backend-commit` and `--mcp-tools`): a scoped preview
  whose `sdkgen/contracts/SOURCE.json` names the non-Skills baseline
  (`non_skills_sdk_commit`, `non_skills_slice_sha256`, checked via
  `--skills-baseline-sdk`), or a full commit-pinned or release sync (no
  baseline fields, or no `SOURCE.json` with a `BACKEND_VERSION`). A
  `SOURCE.json` with only one of the two baseline fields fails the build.

Both modes regenerate and check the Python and TypeScript clients and reject
changes outside the generator-owned files. Product CI checks the **shipped
Skills subset**, as declared in `sdkgen/catalog/operations.yaml`: each SDK
method must match the backend, including effective parameters and reachable
models; each shipped MCP tool must match its backend binding, group, access
and other declared settings (including page-size limits). Missing or changed
shipped entries fail. Additional backend methods and tools do not: the pair
receipt lists them under `contract.coverage.skills_operations.not_wrapped`
(`METHOD /path`) and `contract.coverage.skills_mcp_tools.not_wrapped` (names).
Full MCP inventory parity is the SDK repository's gate. On a backend release,
`.github/workflows/sdk-sync.yml` opens the SDK sync PR.

`skill-packages` builds the support application in its own isolated step
(so an incompatible J6 wheel does not cancel F6 or campaign clients, while J6
consumers and `skills-receipts` still fail closed); 061 and 063 use that
artifact and the same verified SDK wheel.

**What to verify.** The schema-2 `pair.json` contains the three full commits in
`sources` and the two resolved branch names in `branches`. `contract.sync_mode`
is `full` or `scoped`. For the scoped sync, `contract.source` is the
regenerated `x-contract-sources` and `contract.sha256` hashes `swagger.json`;
for the legacy layouts, `contract.source` is the `SOURCE.json` metadata and
`contract.sha256` hashes `swagger.json`, `mcp-tools.json` and `SOURCE.json`.
`artifacts` records the
filename and SHA-256 for each of `sdk_python`, `traceai_python`, `sdk_ts`,
`traceai_ts`, and `semconv_ts`. The producer emits the pair receipt digest and
SDK wheel digest separately from the artifact. Consumers verify the supplied
bytes; they never resolve a branch or build a replacement SDK.

On an isolated worker, set `CTXHUB_APP_COMMIT`, `SDK_COMMIT`, `TRACEAI_COMMIT`,
and `SKILL_TRACE_PAIR_SHA256` from the independent producer outputs. Run
`e2e/stack/prepare-skill-traces.sh packages <dist>` to stage the archives, or
`interpreters <dist> <new-dir>` to prepare traced and plain Python installs.
A checksum computed only from a downloaded package directory cannot authenticate it.

Only the Skills E2E cohorts set `VITE_SKILL_TRACES=on` at container start (via
`docker-compose.e2e.yml` / `docker-compose.standalone-e2e.yml`, overriding the default `off` in
the shared `frontend` image). Host cases, and the `campaign-installation-only` cohort for its
skill-traces switch flows, receive
`SKILL_TRACES_PYTHON` (SDK with telemetry) and `SKILL_TRACES_NO_OTEL_PYTHON`
(plain SDK, OpenTelemetry explicitly absent). Inventory and rollout clients use
`CTXHUB_J5_PYTHON`; `E2E_SKILLS_CAMPAIGNS_ENABLED` is false for inventory and
true **before boot** on each campaign runner. The J6 application and guest
consume the same two wheel bytes via `J6_WHEELS`; `J6_APP_PYTHON` points to a
fresh host install. The venv is never transported to another runner.

F6 runs with `E2E_STACK=standalone E2E_STANDALONE_NETWORK=typescript` for both
stack boot and Playwright. Prepare with `prepare-skill-traces.sh typescript <dist>`;
only the client image is built and joined to the app on the internal network.
No native verification service or callback is configured. Run incompatible
standalone topologies on different workers or take the first stack down first.

`e2e/scripts/skills-coverage.json` lists the required (cohort, case) pairs for
each numbered Skills case, the two Observe cases and three named harnesses. `run-skill-cohort.sh <cohort>` uses
Playwright discovery with the normal quarantine/live policy, checks real JSON
results for one pass (not a skip, expected failure or retry) and emits only
the case identities, tested SHA and relevant package digests. The ordinary suite
selects the complement without requiring a complete Skills inventory. Catalog
validation runs separately; Skills discovery and pass reconciliation fail if a
required identity is missing. The required **E2E Tests Pass** aggregate also
checks job outcomes, downloads the same-run package pair and verifies it against
the independent receipt digest and all three expected commits before reconciling
passes against the verified SDK wheel. A skipped or cancelled applicable worker
cannot pass.
Private browser output, raw attachments and actor inputs are not uploaded. A failed
cohort case with a captured page has a masked PNG in `skills-failure-screenshots-*`
for three days. A passing case contributes no screenshot to that artifact.
On the host, R7 executes and inspects each client's copied plan with the plain
interpreter, then verifies the installed lock. Case 021 checks the disabled
runtime UI on distributed and the enabled UI on native; an attached backend
with no topology declared is checked against its own targets API.

### Registered Skills journeys on hosted runners (Blacksmith override)

`e2e-ci.yml` calls `skills-e2e-journeys.yml` **in the same Actions run**, after
both package producers succeed. Each of the seven cases runs on its own
ephemeral runner, all seven in parallel:

| Runner | When | Resources |
| --- | --- | --- |
| GitHub-hosted `ubuntu-24.04` (default, no charge for this public repository) | Repository variable `SKILLS_JOURNEY_RUNNER` unset or any value other than `blacksmith` | 4 vCPU, 16 GB RAM, about 14 GB free on `/`. Docker moves to `/mnt` (about 65 GB free) first, as in the hosted E2E jobs, and the build cache is pruned before the stack boots |
| Blacksmith `blacksmith-8vcpu-ubuntu-2404` (paid, occasional use only) | `SKILLS_JOURNEY_RUNNER` set to `blacksmith` | 8 vCPU, 32 GB RAM, 160 GB disk |

The override is for occasional, explicitly chosen runs only. If hosted runners
stop being free or stop fitting, the next tier is the GCP test project, not
Blacksmith. While set, the override applies to every journey of every run and
nothing caps it, so clear it afterwards: total Blacksmith spend must stay within
$10 per day. Actions expression comparison ignores case, so `Blacksmith`
also selects it. Both runners share the same 185-minute job limit (170 minutes
for the case), which keeps the journeys inside the merge queue's 240-minute check
timeout; the hosted runner builds the images cold on half the CPUs, so a case
takes longer there.

On a pull request, only the journeys the change can affect
run (`journeys` in the `changes` job of `e2e-ci.yml`): a change to shared Skills
code, the stack or these workflows runs all seven, a journey-only change runs
that journey, and an unrelated change runs none. Fork PRs run none (untrusted code never gets a journey runner); the dev push after merge runs all seven. Pushes to dev and main, merge
groups and nightly runs always run all seven. The runner verifies the pair against the producer digest and
the exact tested SHA; 063 also verifies the application wheel instead of
rebuilding it. The aggregate requires a first-attempt receipt for each selected case:

| Case                     | Stack                                       | Evidence required                                                                                                                                                                                                                        |
| ------------------------ | ------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| SKILLS-E2E-056           | Standalone, campaigns on                    | Protected CLI refuses without Checkpoint P; no counts or campaign writes                                                                                                                                                                 |
| SKILLS-E2E-057, 058, 059 | Standalone, campaigns on, one runner per ID | Native Codex against loopback; cold adoption, recurring rollout and recovery each complete separately. No Checkpoint P or real-GitHub claim                                                                                              |
| SKILLS-E2E-063           | Standalone                                  | Registered recovery with the same SDK and support-application wheels in an isolated container guest; eight faults, not E2B                                                                                                               |
| J3 driver                | Distributed                                 | Provision three v1 parents over v7, one pinned; execute the configured registered driver with the paired SDK. Require exit zero, a completed report bound to its registration and checkout, complete observations and confirmed teardown |
| J4 driver                | Distributed                                 | Both cold and configured registered journeys exit zero with distinct completed reports for their own registrations and running backend image                                                                                             |

How it is kept safe and private:

1. The jobs hold only `contents: read`. There is no cloud identity, SSH key, package credential or personal API key; each case creates its own synthetic actors. Fork PRs never enter the job and cannot satisfy coverage through a skip.
2. The job log is public, so the worker sends all build, stack and Playwright output to a private file on the runner, which is discarded with it. Only fixed stage names, UTC timestamps, failure locations and the validated result JSON are uploaded as the seven `skills-journey-*` artifacts.
3. Each result carries the job's own runner identity and this Actions run ID: `environment: github` with runner `ubuntu-24.04`, or `environment: blacksmith` with runner `blacksmith-8vcpu-ubuntu-2404`. Both values come from the job's `runs-on` condition and env, never from pull request input, and on the hosted runner the worker also requires GitHub's `RUNNER_ENVIRONMENT=github-hosted`. `skills-coverage.py reconcile --run-id` accepts only these two exact pairs, with every record matching its file, and only this run's results, so an earlier run, another commit, an unknown runner or a crossed environment/label does not count.
4. The Blacksmith GitHub app must have access to this repository for the override to work. Set the required branch/merge-queue check to **E2E Tests Pass**.
