# Simulation Live View — Rollout, Observability, and Rollback Runbook

Operational guide for shipping, verifying, monitoring, and rolling back
**Simulation Live View** (`simulate.liveView`) across the Django/Channels
platform backend, Temporal runner workers, and the Agent Learning Kit (ALK)
hosted sandbox runtime.

> **Runbook status & TBD markers:** This runbook is grounded in `dev` and the
> frozen `LV-03` contract (`api_contracts/harness/live-view.md`,
> `api_contracts/harness/outbound-channels.md` v1.4). Concrete migration
> filenames, column/table names, Python helper paths, Redis key prefixes, and
> structured log event names introduced by still-unmerged implementation PRs
> (`LV-B1`, `LV-B2`, `LV-B4`, `LV-B7`, `LV-B8`, `LV-B13`, `LV-B14`) are
> explicitly marked **`TBD: fill in when LV-B* merges`** and must be populated
> and verified before Gate G5 cutover.

- **Companion contracts:**
  - `api_contracts/harness/live-view.md` (API, WebSocket, feature flag, security)
  - `api_contracts/harness/outbound-channels.md` (Outbound Vocabulary v1.4)
- **Key architectural invariants:**
  - **Receipts remain truth:** live events drive the live UI only. Once a result
    receipt lands for a trial, it overrides any live projection and the trial
    never reports `state: "running"`.
  - **Platform first, ALK second (G2 -> G3):** platform ingestion rejects
    unknown event types per event (`event_type_unknown`). `LV-B1` must deploy to
    every production region before any ALK runtime emitting v1.4 events is
    pinned.
  - **Push is an accelerator:** WebSocket push (`run-live-<test_execution_id>`)
    accelerates delivery; clients catch up on connect, reconnect, or sequence
    gaps via `GET .../live/events/?after=<cursor>` and fall back to 3 s snapshot
    polling if sockets fail.
  - **Single fail-closed read kill switch:** `simulate.liveView` gates Live View
    REST read/management endpoints, WebSocket connections, public share reports,
    and `RunDetail.jsx` live UI. Disabling the flag restores the previous run
    page with zero database rollback (see
    [§5.1 In-flight v1.4 guests](#in-flight-v14-guests) for ingestion behavior).

---

## 1. Pre-Flight & Release Gate Checklist (G1–G5)

Do not advance to the next gate until every exit check on the current gate is
green.

| Gate   | Scope                                                                       | Prerequisite                                          | Signoff          |
| ------ | --------------------------------------------------------------------------- | ----------------------------------------------------- | ---------------- |
| **G1** | Contract freeze (`LV-03`)                                                   | None                                                  | Contract review  |
| **G2** | Backend v1.4 ingestion (`LV-B1`) deployed to US + EU prod                   | G1                                                    | Release operator |
| **G3** | ALK v1.4 release + E2B template & Daytona snapshot pin                      | **G2 verified in US + EU prod**                       | Release operator |
| **G4** | Full E2E, load, contract, and live-provider qualification (`LV-Q1`–`LV-Q5`) | G1–G3 + all Wave 1 tasks merged into `feat/live-view` | QA & reviewer    |
| **G5** | Merge `feat/live-view` -> `dev` -> `main` and phased flag rollout           | G4 green, zero open rechecks, all runbook TBDs filled | Release owner    |

### Gate G1 — Contract Freeze (`LV-03`)

- [ ] `api_contracts/harness/live-view.md` and
      `api_contracts/harness/outbound-channels.md` (v1.4 section) approved with
      `kind: contract`.
- [ ] Generated frontend contracts and OpenAPI schema are in sync:
      `yarn contracts:check` passes with zero drift.
- [ ] Contract test suite passes:
      `uv run pytest simulate/tests/test_live_view_api_contract.py`.
- [ ] Feature flag defaults confirmed fail-closed in deployment configs:
      `SIMULATE_LIVE_VIEW_ENABLED=false` and `SIMULATE_LIVE_VIEW_ORG_IDS=""`.

### Gate G2 — Production Backend Ingestion Readiness (`LV-B1`)

- [ ] `LV-B1` additive migration applied cleanly in **both US and EU
      production** (`TBD: fill in exact migration filename when LV-B1 merges`): - Contracted guest liveness column:
      `simulate_hosted_harness_attempt.last_guest_event_at` (`TIMESTAMPTZ NULL`) - Platform-assigned contiguous per-run live sequence columns
      (`TBD: fill in exact column names on simulate_hosted_harness_event and simulate_hosted_harness_job when LV-B1 merges`)
- [ ] Event ingestion allow-list (`_EVENT_TYPES` in
      `futureagi/simulate/services/hosted_harness_ingestion.py`) accepts all six
      v1.4 event types (`heartbeat`, `scenario_turn`, `scenario_grading`,
      `provider_paused`, `provider_resumed`, `call_monitor`) plus extended
      `call_connected` on `phone` and `livekit`.
- [ ] `call_monitor.listen_url` is redacted to
      `{scenario_key, provider, expires_at, redacted: true}` before DB write and
      stored only in ephemeral Redis with TTL <= min(call length, `expires_at`,
      3600 s) (`TBD: fill in exact cache key prefix when LV-B1/LV-B14 merge`).
- [ ] `HostedHarnessAttempt.last_guest_event_at` updates only on accepted guest
      event batches (never on the 15 s Temporal sandbox poll).
- [ ] Post-G2 schema check
      ([Query 2.1](#query-21-post-g2-schema-verification-us-and-eu-prod)) passes
      in **both US and EU production**.

### Gate G3 — ALK Release & Sandbox Runtime Pin

> **Hard stop:** Never start Gate G3 until Gate G2 is live and verified in
> **every** production region that shares the pinned ALK template or snapshot.

- [ ] Trial-scoped tool-trace fix (`LV-P1` / ALK `#459`) is on ALK `dev` before
      `LV-A3c` merges.
- [ ] All ALK Wave 1 tasks (`LV-A1`–`LV-A6`) are merged into ALK `feat/live-view`
      and merged to ALK `dev` with `uv run pytest tests/harness/` green.
- [ ] Cut release branch `release/dev-<sha>` from ALK `dev`, bump package
      version, and merge to ALK `main`.
- [ ] Approve manual GitHub Actions environments in
      `agent-learning-kit/.github/workflows/publish-pypi.yml`: 1. `pypi` — publishes the updated Python package to PyPI. 2. `e2b-template` — builds and certifies the E2B hosted template and opens
      the pin PR in `future-agi/deployment` updating
      `ALK_E2B_TEMPLATE_REFERENCE` and `ALK_E2B_TEMPLATE_BUILD_ID`.
- [ ] Run manual workflow
      `agent-learning-kit/.github/workflows/daytona-snapshot.yml`
      (`workflow_dispatch` with incremented `snapshot_name`, e.g.
      `alk-hosted-v<N>`) and update `ALK_DAYTONA_SNAPSHOT` and
      `ALK_DAYTONA_SNAPSHOT_DIGEST` in `future-agi/deployment`.
- [ ] Deploy the `future-agi/deployment` pin PR to staging first, run
      [Queries 2.2–2.4](#22-post-g2-and-post-g3-verification-queries), then
      promote the pin to US + EU production and re-run Queries 2.2–2.4.

### Gate G4 — Integration, Load, Live Provider & Security Signoff

- [ ] Backend integration suite (`LV-Q1`) passes across all fake-guest scripts
      (`T1`–`T22` invariants: count arithmetic, receipt-overrides-live,
      `last_event_at` poll isolation, stop history, `cleanup_failed` 30-min cap,
      `listen_url` containment, share link isolation), and the orphaned
      `queued`-run Temporal sweeper (`LV-B7`, re-dispatching jobs with no
      workflow after 2 min; `TBD: fill in exact schedule name when LV-B7 merges`)
      is registered.
- [ ] All 17 Playwright E2E flows (`LV-Q2`, `E2E-1` through `E2E-17`) pass on
      `feat/live-view` against `HARNESS_GUEST_DRIVER=fake`, including `E2E-17`
      confirming unchanged legacy behavior when `simulate.liveView` is off.
- [ ] Load test (`LV-Q4`) meets SLO targets at max v1 scale (500 concurrent
      trials emitting 1 turn / 2 s + 5 s heartbeats + 200 concurrent WebSocket
      subscribers on one run): - Event ingest `p95 < 200 ms` - Live snapshot `p95 < 300 ms` - Zero dropped or duplicated events across WebSocket reconnect and gap
      resync
- [ ] Real ALK ↔ platform contract test (`LV-Q5`) passes with zero rejected v1.4
      events.
- [ ] Opt-in live provider smoke (`LV-Q3`, `LIVE_VIEW_LIVE=1`) passes on Vapi
      and Retell (turns stream while calls are active, stop confirmed, Vapi
      Listen live works and expires cleanly on call end).
- [ ] All `TBD` identifiers in Sections 1, 2, 4, and 5 of this runbook have been
      replaced with the merged names from `LV-B1`, `LV-B2`, `LV-B4`, `LV-B7`,
      `LV-B8`, `LV-B13`, and `LV-B14`, and every alert rule has been tested in
      staging.
- [ ] Zero open review rechecks on any `LV-*` PR.

### Gate G5 — Integration Merge & Phased Enablement

- [ ] Merge `feat/live-view` into `dev` using a normal merge commit (never
      squash).
- [ ] Verify staging deploys cleanly with `SIMULATE_LIVE_VIEW_ENABLED=false`
      first, then enable on the staging internal org for smoke validation.
- [ ] Promote `dev` -> `main` (US + EU prod) in **Phase 0** (flag off), confirm
      zero regressions on existing runs, then execute Section 3 Phases 1 -> 3.

---

## 2. Deploy Ordering (G2 -> G3) & Verification Queries

### 2.1 Why `LV-B1` (G2) Must Ship to US + EU Prod Before ALK (G3)

Platform event ingestion
(`futureagi/simulate/services/hosted_harness_ingestion.py`) validates incoming
guest events against a closed allow-list (`_EVENT_TYPES`). Any event whose
`type` is absent from `_EVENT_TYPES` is rejected per event with
`rejection_code = "event_type_unknown"` and persisted with `accepted = false`.

Although ALK treats event emission as best-effort (an older platform rejecting
v1.4 events does not fail trials; verified by `LV-A6` / `T4`), pinning a v1.4
ALK runtime before `LV-B1` is live in every region causes immediate operational
degradation:

1. **Rejection storm:** every 5 s `heartbeat` and per-turn `scenario_turn` is
   rejected with `event_type_unknown`, inflating `simulate_hosted_harness_event`
   with rejected rows and noisy error logs inside every guest spool.
2. **Broken liveness & false stall alerts:** `last_guest_event_at` is absent or
   never advances on rejected heartbeats, causing false `"No heartbeat"` stalled
   banners once the UI flag turns on.
3. **Missing per-run sequence and redaction:** platform-assigned contiguous live
   event sequences (`api_contracts/harness/live-view.md` §4.2) will not populate
   for live cursor catch-up, and `call_monitor` capability URLs will not be
   cached or redacted on ingest.

Deploying `LV-B1` first has **zero downside**: pre-v1.4 ALK sandboxes continue
emitting v1.3 events (`stage_changed`, `scenario_started`, `call_connected`,
`terminal`), which `LV-B1` accepts identically and projects into a working
trial-level live view (`T5` / `E2E-13`) until G3 arrives.

### 2.2 Post-G2 and Post-G3 Verification Queries

Run all SQL queries read-only against the target region's PostgreSQL replica (or
primary with a short statement timeout).

#### Query 2.1: Post-G2 Schema Verification (US and EU Prod)

Run in **both US and EU production** before cutting G3. Verifies the contracted
guest-liveness column exists (expect **1 row**; extend this query with the exact
per-run live sequence columns once `LV-B1` merges):

```sql
SELECT table_name, column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = 'public'
  AND (
    (table_name = 'simulate_hosted_harness_attempt' AND column_name = 'last_guest_event_at')
    -- TBD: fill in when LV-B1 merges — add the exact per-run live sequence
    -- column checks on simulate_hosted_harness_event and simulate_hosted_harness_job.
  )
ORDER BY table_name, column_name;
```

#### Query 2.2: Post-G3 v1.4 Event Acceptance and Rejections

Run after the first runs execute on the newly pinned ALK template/snapshot.
Expect `accepted = true` across v1.4 types and **0 rows** with
`rejection_code = 'event_type_unknown'` (uses only existing `dev` columns on
`simulate_hosted_harness_event`):

```sql
SELECT
  event_type,
  accepted,
  rejection_code,
  COUNT(*) AS event_count,
  MAX(created_at) AS last_seen_at
FROM simulate_hosted_harness_event
WHERE created_at >= NOW() - INTERVAL '30 minutes'
  AND (
    event_type IN (
      'heartbeat',
      'scenario_turn',
      'scenario_grading',
      'provider_paused',
      'provider_resumed',
      'call_monitor',
      'call_connected'
    )
    OR accepted = FALSE
  )
GROUP BY event_type, accepted, rejection_code
ORDER BY accepted ASC, event_count DESC;
```

#### Query 2.3: Post-G3 `call_monitor.listen_url` Redaction Audit

Verify that **zero** persisted event rows store a raw `listen_url` or WebSocket
URI, and that accepted `call_monitor` rows carry `redacted = true` (uses only
existing `dev` columns on `simulate_hosted_harness_event`):

```sql
-- Must return 0 rows (leak & redaction check)
SELECT event_id, attempt_id, event_type, accepted, created_at
FROM simulate_hosted_harness_event
WHERE created_at >= NOW() - INTERVAL '24 hours'
  AND event_type = 'call_monitor'
  AND (
    (
      payload IS NOT NULL
      AND (payload ? 'listen_url' OR payload::text ~* 'wss?://')
    )
    OR (
      accepted = TRUE
      AND (payload IS NULL OR COALESCE(payload->>'redacted', '') <> 'true')
    )
  )
LIMIT 20;
```

#### Query 2.4: Post-G3 `last_guest_event_at` and Per-Run Live Sequence Check

1. Confirm `last_guest_event_at` (contracted for `LV-B1`) advances on active
   v1.4 attempts independently of the 15 s platform poll (`heartbeat_at`):

```sql
SELECT
  id AS attempt_id,
  job_id,
  state,
  snapshot_name,
  last_guest_event_at,
  heartbeat_at,
  ROUND(EXTRACT(EPOCH FROM (NOW() - last_guest_event_at))::numeric, 1) AS guest_event_age_s
FROM simulate_hosted_harness_attempt
WHERE state IN ('provisioning', 'running')
ORDER BY created_at DESC
LIMIT 20;
```

2. **Contiguous per-run live sequence check (`TBD: fill in when LV-B1 merges`):**
   once `LV-B1` merges and pins the exact sequence column name on
   `simulate_hosted_harness_event`, add a verification query confirming that
   accepted `log` events have `NULL` in the live sequence column while every
   accepted `LiveViewEventType` row receives a positive, contiguous sequence
   value.

---

## 3. Feature Flag Rollout Plan (`simulate.liveView`)

### 3.1 Configuration & Fail-Closed Mechanics

Live View is controlled by two Django environment variables defined in `LV-03`
(`futureagi/tfc/settings/settings.py`) and evaluated by
`simulate.services.live_view_flag.live_view_enabled(org=...)`:

| Environment variable         | Format                                  | Default | Behavior                                                                      |
| ---------------------------- | --------------------------------------- | ------- | ----------------------------------------------------------------------------- |
| `SIMULATE_LIVE_VIEW_ENABLED` | `true` / `1` / `yes` (case-insensitive) | `false` | Enables `simulate.liveView` globally for all organizations                    |
| `SIMULATE_LIVE_VIEW_ORG_IDS` | Comma-separated organization UUIDs      | `""`    | Enables `simulate.liveView` only for listed orgs while global flag is `false` |

- **Capability surface:** `GET /api/capabilities/` returns
  `features["simulate.liveView"].allowed`. The frontend gates `RunDetail.jsx`
  with `useFeatureAllowed(CAPABILITY.SIMULATE_LIVE_VIEW)`.
- **Fail-closed contract when disabled for an organization:**
  - All authenticated Live View REST endpoints (`/live/`, `/live/events/`,
    `/live/trials/{id}/`, `/resume-plan/`, `/cost/`, `/share/`, `/run-groups/`)
    return `404` with `{"code": "live_view_disabled"}`.
  - **Public share links (`GET /simulate/v3/shared-runs/{token}/`):** in
    `LV-03`'s stub (`SharedRunReportView` in `futureagi/simulate/views/run_live.py`),
    the endpoint uses `_check_live_view_gate(request, check_org=False)`, so it
    evaluates only the global `SIMULATE_LIVE_VIEW_ENABLED` flag and returns
    `404` during Phases 1–2 (org allowlist only). Once **`LV-B13` merges**,
    `SharedRunReportView` resolves `org = execution.organization` from the share
    token before calling `live_view_enabled(org=execution.organization)` (per
    `api_contracts/harness/live-view.md` §1 and §6.7), enabling share links for
    allowlisted orgs in Phases 1–2 while returning `404` for disabled orgs,
    invalid tokens, expired tokens, and revoked tokens.
  - **WebSocket (`ws(s)://<PLATFORM_HOST>/ws/simulate/runs/{execution_id}/`):**
    rejects connections when disabled (`TBD: fill in exact flag-off close code when LV-B4 merges`; `api_contracts/harness/live-view.md` §5 currently
    defines `4401`/`4403`/`1008` for unauthorized/forbidden connections).
  - `RunDetail.jsx` renders the pre-existing run page unchanged.
- **Apply mechanism:** Django reads both env vars at process startup. After
  updating deployment values, perform a rolling restart of the Django web and
  ASGI/WebSocket deployments so every replica loads the updated settings.

### 3.2 Phased Rollout Schedule

| Phase                              | `SIMULATE_LIVE_VIEW_ENABLED` | `SIMULATE_LIVE_VIEW_ORG_IDS`                                | Target audience                      | Minimum bake                       |
| ---------------------------------- | ---------------------------- | ----------------------------------------------------------- | ------------------------------------ | ---------------------------------- |
| **Phase 0 — Off (Dark Launch)**    | `false`                      | `""`                                                        | Nobody (code & G2/G3 live)           | Until G4/G5 + Queries 2.1–2.4 pass |
| **Phase 1 — Internal Org**         | `false`                      | `"<INTERNAL_ORG_UUID>"`                                     | Internal dogfood org only            | 24–48 hours                        |
| **Phase 2 — Beta Orgs**            | `false`                      | `"<INTERNAL_ORG_UUID>,<BETA_ORG_UUID_1>,<BETA_ORG_UUID_2>"` | Selected design-partner orgs         | 3–5 business days                  |
| **Phase 3 — General Availability** | `true`                       | `""`                                                        | All organizations (region by region) | 24 hours per region                |

### 3.3 Phase Verification & Promotion Gates

#### Phase 0 -> Phase 1 (Dark Launch Verification)

1. Confirm `GET /api/capabilities/` for a test user returns
   `features["simulate.liveView"].allowed === false`.
2. Confirm `GET /simulate/v3/test-executions/<EXECUTION_ID>/live/` returns HTTP
   `404` with `code: "live_view_disabled"`.
3. Confirm existing simulation runs complete normally on the legacy run page and
   Queries 2.2–2.4 pass in both US and EU prod.

#### Phase 1 -> Phase 2 (Internal Dogfood Exit Criteria)

Set `SIMULATE_LIVE_VIEW_ORG_IDS="<INTERNAL_ORG_UUID>"` and roll web + ASGI pods.
Verify all of the following inside the internal organization before inviting
beta customers:

- [ ] `GET /api/capabilities/` returns `allowed: true` for `<INTERNAL_ORG_UUID>`
      and `allowed: false` for a non-allowlisted control org.
- [ ] Run end-to-end smoke across every v1 stage type: - Voice (`vapi` with Listen live, `retell`, `livekit` or `phone`) - Chat / code agent (`github` or `remote` with inline tool calls) - MCP tool log (`mcp_client`) - Multi-agent run with worker lanes and handoffs
- [ ] Exercise operational flows: mid-run page reload (run remains live), Stop
      confirmation + stop history, Retry N interrupted (`resume-plan`), Cost
      drawer (`provisional` -> `final`), and Run groups.
- [ ] **Public share link validation (prerequisite: `LV-B13` merged):** once
      `LV-B13` has merged org-token resolution in `SharedRunReportView`, verify
      share link create, unauthenticated read (confirming response omits
      `listen_url` and mutation controls), and revoke in Phase 1. If `LV-B13`
      has not yet landed org-token resolution, defer unauthenticated share-link
      validation to Phase 3 (`SIMULATE_LIVE_VIEW_ENABLED=true`).
- [ ] Zero `event_type_unknown`, zero `listen_url` redaction violations
      (Query 2.3), ingest `p95 < 200 ms`, snapshot `p95 < 300 ms`.

#### Phase 2 -> Phase 3 (Beta Cohort Exit Criteria)

Add opted-in beta org UUIDs to `SIMULATE_LIVE_VIEW_ORG_IDS` (keep
`<INTERNAL_ORG_UUID>` included) and roll web + ASGI pods. After 3–5 business
days:

- [ ] Zero cross-org or workspace authorization errors and no unexpected `4403`
      bursts.
- [ ] WebSocket reconnect + gap resync handles pod restarts cleanly with no
      frozen counts or duplicate turns.
- [ ] Redis cache memory, channel layer pub/sub latency, and PostgreSQL CPU on
      `simulate_hosted_harness_event` remain well within headroom.
- [ ] Zero unresolved 30-minute `cleanup_failed` retry-cap alerts.

#### Phase 3 (General Availability)

1. Enable `SIMULATE_LIVE_VIEW_ENABLED=true` in one production region first, roll
   web + ASGI pods, and monitor dashboards for 24 hours.
2. Repeat in the second production region.
3. Once both regions are stable for 48 hours, clear
   `SIMULATE_LIVE_VIEW_ORG_IDS=""` in a cleanup config change.

---

## 4. Observability, Dashboards & Alerts

### 4.1 Telemetry Sources & Label Conventions

- **Service naming (`futureagi/tfc/telemetry/config.py`):** telemetry service
  names are composed as `{OTEL_SERVICE_NAME}-{component}` (default base
  `futureagi-backend`, yielding e.g. `futureagi-backend-django`,
  `futureagi-backend-celery`, `futureagi-backend-temporal`). Because LogQL and
  PromQL regex matchers are anchored, always match with
  `service_name=~"futureagi-backend.*"` for Django/ASGI and
  `service_name=~".*temporal.*"` for Temporal workers.
- **Loki (structured logs):** Django emits JSON via `django_structlog`
  (`futureagi/tfc/logging/`) with `event`, `logger`, `level`, `region`,
  `organization_id`, and `otel_trace_id`. Adapt label names (`service_name`,
  `region`) if your deployment's log shipper renames them.
- **Mimir (Prometheus / OTel metrics):** Django HTTP server spans are exported
  via `DjangoInstrumentor` (`futureagi/tfc/telemetry/instrumentation.py`). The
  PromQL examples below use standard OTel spanmetrics histogram conventions
  (`traces_spanmetrics_latency_bucket`); adjust metric and route label names
  (`span_name` / `http_route`) to match your collector configuration.
- **PostgreSQL (read-only queries):** authoritative source for per-event
  rejections (`simulate_hosted_harness_event`), guest heartbeat staleness
  (`simulate_hosted_harness_attempt.last_guest_event_at` once `LV-B1` merges),
  and `cleanup_failed` jobs (`simulate_hosted_harness_job.cancel_confirmed_by`).

### 4.2 Recommended Grafana Dashboard (`Simulation Live View`)

| Panel                                   | Data source       | Signal / Metric                                                                                     | Healthy baseline                                     |
| --------------------------------------- | ----------------- | --------------------------------------------------------------------------------------------------- | ---------------------------------------------------- |
| Event ingest rate & rejections by type  | PostgreSQL / Loki | `simulate_hosted_harness_event` (`accepted`, `rejection_code`) + HTTP `POST .../events/`            | `0` `event_type_unknown`; `< 0.5%` schema rejections |
| Event ingest latency (p50 / p95 / p99)  | Mimir             | `POST /simulate/api/harness/attempts/{id}/events/`                                                  | `p95 < 200 ms`                                       |
| Live snapshot latency (p50 / p95 / p99) | Mimir             | `GET /simulate/v3/test-executions/{id}/live/`                                                       | `p95 < 300 ms`                                       |
| Snapshot & listen-URL cache errors      | Loki              | Cache read/write failure logs (`TBD: fill in exact event names when LV-B1/LV-B2/LV-B14 merge`)      | `0 / min`                                            |
| Active WebSocket connections            | Mimir / ingress   | Open connections on `/ws/simulate/runs/*`                                                           | Tracks active viewers smoothly                       |
| WebSocket connects & close codes        | Loki / ingress    | Close codes `4401`, `4403`, `1008` + internal errors (`TBD: fill in exact log events on LV-B4`)     | Normal closes `1000`/`1001`; server errors `0`       |
| WebSocket publish & redaction safety    | Loki              | Channel publish failure + redaction guard logs (`TBD: fill in exact event names when LV-B4 merges`) | `0 / min` (any leak trigger = page)                  |
| Stalled active runs (> 15 s guest gap)  | PostgreSQL        | `NOW() - last_guest_event_at > 15s` on active v1.4 attempts                                         | `0` sustained `> 60 s`                               |
| Provider 429/503 pauses by provider     | PostgreSQL        | `provider_paused` vs `provider_resumed` events + `provider_rate_limited` trials                     | Sporadic, clears within `Retry-After`                |
| Cleanup failures & 30-min cap alerts    | Loki / PostgreSQL | `simulate_hosted_harness_job.cancel_confirmed_by = 'cleanup_failed'` + 30-min cap log (`LV-B8 TBD`) | `0`                                                  |

### 4.3 Exact Queries

#### A. Event Rejections by Type (`event_type_unknown`, Schema Validation, Conflicts)

**PostgreSQL** (verified on `dev`; authoritative per-event breakdown across all
existing `hosted_harness_ingestion.py` rejection codes: `event_type_unknown`,
`event_payload_invalid`, `event_payload_too_large`, `digest_mismatch`,
`scenario_unknown`, `event_id_conflict`, `event_sequence_conflict`,
`terminal_conflict`, `invalid_jsonb_string`):

```sql
SELECT
  date_trunc('minute', created_at) AS bucket,
  event_type,
  rejection_code,
  COUNT(*) AS rejected_count
FROM simulate_hosted_harness_event
WHERE created_at >= NOW() - INTERVAL '1 hour'
  AND accepted = FALSE
GROUP BY 1, 2, 3
ORDER BY 1 DESC, 4 DESC;
```

**Loki (LogQL)** — HTTP-level 4xx/5xx failures on the event ingestion endpoint
(uses `dev`-verified `django_structlog` `request_finished` event):

```logql
sum by (code, region) (
  count_over_time(
    {service_name=~"futureagi-backend.*"}
      | json
      | event="request_finished"
      | request=~"POST /simulate/api/harness/attempts/[^/]+/events/.*"
      | code>=400 [5m]
  )
)
```

#### B. WebSocket Active Connections, Close Codes (`4401`/`4403`/`1008`) & Push Errors

Contracted WebSocket route:
`ws(s)://<PLATFORM_HOST>/ws/simulate/runs/{test_execution_id}/?token=<jwt>`
(channel group `run-live-{test_execution_id}`; unauthorized/forbidden sockets
close with `4401`, `4403`, or `1008`).

- **Structured consumer & publish log queries (`TBD: fill in when LV-B4 merges`):**
  populate the Loki LogQL queries below with the exact structured `event` names
  and `close_code` field emitted by the `LV-B4` consumer and realtime publisher
  for:
  1. WebSocket connects and disconnects grouped by `close_code` (`4401`, `4403`,
     `1008`, flag-off close code, and server internal-error close code). Also
     monitor ASGI/ingress non-`101` handshake rejections on
     `/ws/simulate/runs/` for pre-accept closes before `accept()`.
  2. Channel-layer publish failures and membership/access recheck failures.
  3. Any defense-in-depth sensitive-field redaction guard trigger (must always
     be `0` — page immediately).

```logql
# TBD: replace <WS_DISCONNECTED_EVENT> with the exact event name when LV-B4 merges
sum by (close_code, region) (
  count_over_time(
    {service_name=~"futureagi-backend.*"}
      | json
      | event="<WS_DISCONNECTED_EVENT>"
      | close_code=~"4401|4403|1008|1011" [5m]
  )
)
```

**Mimir (PromQL)** — Active WebSocket connections (adapt ingress/ASGI gauge name
to your proxy or ASGI server):

```promql
# Example using ingress/ASGI active WebSocket gauge filtered to the live-view path
sum by (region) (
  asgi_websocket_connections_active{path_template="/ws/simulate/runs/{test_execution_id}/"}
)
```

_(If your ASGI layer does not export an active-connection gauge yet, monitor
open WebSocket upgrades at the ingress/load balancer on `/ws/simulate/runs/` and
channel-layer memory/connections on the `CHANNEL_LAYERS` Redis instance.)_

#### C. Snapshot Latency p95 (< 300 ms), Ingest Latency p95 (< 200 ms) & Cache Health

**Mimir (PromQL)** — Endpoint p95 latency (OTel spanmetrics example; values in
milliseconds):

```promql
# Live snapshot p95 (SLO: < 300 ms)
histogram_quantile(
  0.95,
  sum by (le, region) (
    rate(
      traces_spanmetrics_latency_bucket{
        service_name=~"futureagi-backend.*",
        span_name=~"GET /simulate/v3/test-executions/.*/live/?"
      }[5m]
    )
  )
)

# Event batch ingest p95 (SLO: < 200 ms)
histogram_quantile(
  0.95,
  sum by (le, region) (
    rate(
      traces_spanmetrics_latency_bucket{
        service_name=~"futureagi-backend.*",
        span_name=~"POST /simulate/api/harness/attempts/.*/events/?"
      }[5m]
    )
  )
)
```

**Loki (LogQL)** — Snapshot & listen-URL Redis cache failures
(`TBD: fill in exact cache-failure log event names when LV-B1, LV-B2, and LV-B14 merge`):
spikes indicate Redis degradation forcing DB fallback on `/live/` and failing
closed on Vapi Listen live.

```logql
# TBD: replace <CACHE_FAILURE_EVENT_REGEX> with merged LV-B2 / LV-B14 log events
sum by (event, region) (
  count_over_time(
    {service_name=~"futureagi-backend.*"}
      | json
      | event=~"<CACHE_FAILURE_EVENT_REGEX>" [5m]
  )
)
```

#### D. Stalled Runs (> 15 s Guest Heartbeat Gap)

ALK v1.4 emits `heartbeat` every 5 s. The UI renders
`"No heartbeat for Ns — the run may be stalled"` whenever
`server_now - last_event_at > 15 s` on an active run. Because `heartbeat_at` is
also written by the 15 s platform poll, always alert on
**`last_guest_event_at`** (contracted for `LV-B1`; never `heartbeat_at`).

**PostgreSQL** — Active v1.4 attempts with a guest heartbeat gap exceeding 15 s
(filtering `last_guest_event_at IS NOT NULL` excludes pre-v1.4 legacy sandboxes;
runnable once `LV-B1` migration is applied):

```sql
SELECT
  a.id AS attempt_id,
  a.job_id,
  a.state,
  a.snapshot_name,
  a.last_guest_event_at,
  a.heartbeat_at AS platform_poll_heartbeat_at,
  ROUND(EXTRACT(EPOCH FROM (NOW() - a.last_guest_event_at))::numeric, 1) AS gap_seconds
FROM simulate_hosted_harness_attempt a
WHERE a.state IN ('provisioning', 'running')
  AND a.last_guest_event_at IS NOT NULL
  AND NOW() - a.last_guest_event_at > INTERVAL '15 seconds'
ORDER BY gap_seconds DESC
LIMIT 50;
```

#### E. Provider 429 / 503 Pauses (`provider_paused` / `provider_resumed`)

The live read model clears `run.pause` on `provider_resumed` or automatically
after `retry_after_s * 3` if a resume event is missed (`api_contracts/harness/live-view.md` §4.1).

**PostgreSQL** (verified on `dev` schema) — Recent provider pauses grouped by
provider and HTTP status code:

```sql
SELECT
  payload->>'provider' AS provider,
  event_type,
  payload->>'status_code' AS status_code,
  COUNT(*) AS events,
  COUNT(DISTINCT attempt_id) AS affected_attempts,
  MAX(created_at) AS last_seen_at
FROM simulate_hosted_harness_event
WHERE created_at >= NOW() - INTERVAL '30 minutes'
  AND accepted = TRUE
  AND event_type IN ('provider_paused', 'provider_resumed')
GROUP BY 1, 2, 3
ORDER BY last_seen_at DESC;
```

#### F. `cleanup_failed` & 30-Minute Cleanup Retry Cap Alerts

On `dev`, when a sandbox stop cannot confirm cleanup within `CLEANUP_GRACE`
(10 min in `futureagi/simulate/services/harness_cancel.py`),
`HostedHarnessJob.cancel_confirmed_by` transitions to `"cleanup_failed"`.
`LV-B8` bounds the `HostedHarnessGatewayWorkflow` cleanup retry loop at 30 min
and emits a structured alert log when exhausted (`TBD: fill in exact constant
name, alert log event, and RunStopRecord db_table when LV-B8 merges`).

**Loki (LogQL)** — Leading indicator already emitted on `dev`
(`hosted_cancel_seal_timeout` in `hosted_harness_gateway.py`):

```logql
sum by (region) (
  count_over_time(
    {service_name=~".*temporal.*"}
      |= "hosted_cancel_seal_timeout" [10m]
  )
)
```

**Loki (LogQL)** — 30-minute cleanup cap alert (`TBD: fill in exact log event
when LV-B8 merges`; page on any hit):

```logql
# TBD: replace <CLEANUP_RETRY_CAP_ALERT_EVENT> with exact LV-B8 workflow log string
sum by (region) (
  count_over_time(
    {service_name=~".*temporal.*"}
      |= "<CLEANUP_RETRY_CAP_ALERT_EVENT>" [5m]
  )
)
```

**PostgreSQL** (verified on `dev` schema) — Identify unverified sandboxes
requiring manual teardown after a `cleanup_failed` alert (`TBD: join/query
RunStopRecord table as well once LV-B8 merges so historical stops across resumes
are included`):

```sql
SELECT
  j.id AS job_id,
  j.test_execution_id,
  j.cancel_confirmed_by,
  j.cancel_requested_at,
  a.id AS attempt_id,
  a.attempt_number,
  a.provider_ref AS sandbox_ref,
  a.cleanup_verified_at
FROM simulate_hosted_harness_job j
JOIN simulate_hosted_harness_attempt a
  ON a.job_id = j.id
WHERE j.cancel_confirmed_by = 'cleanup_failed'
  AND j.cancel_requested_at >= NOW() - INTERVAL '24 hours'
  AND a.cleanup_verified_at IS NULL
ORDER BY j.cancel_requested_at DESC;
```

### 4.4 Alerting Rules Summary

Thresholds marked _(initial)_ should be tuned after Phase 2 traffic baselines.
Alerts referencing unmerged log events must have their `TBD` selectors populated
before Gate G5.

| Alert                           | Severity      | Condition                                                                                     | Source                | First action                                                                                                                            |
| ------------------------------- | ------------- | --------------------------------------------------------------------------------------------- | --------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `LiveViewUnknownEventType`      | **Page**      | Any `rejection_code = 'event_type_unknown'` in 5 m                                            | PostgreSQL / exporter | G2/G3 skew — check region backend SHA vs pinned ALK template; revert G3 pin (§5.2) if G2 is missing                                     |
| `LiveViewListenUrlLeakGuard`    | **Page**      | Query 2.3 > 0 OR WS redaction-guard log > 0 (`TBD: LV-B4`)                                    | PostgreSQL / Loki     | Disable flag (§5.1), revert G3 pin (§5.2) or cancel affected Vapi runs, flush listen-URL cache (§5.3), then flush again once runs drain |
| `LiveViewCleanupRetryExhausted` | **Page**      | 30-min cleanup cap alert log > 0 in 5 m (`TBD: LV-B8`) OR unverified `cleanup_failed` > 30 m  | Loki / PostgreSQL     | Run Section 4.3F SQL to get `sandbox_ref`, verify/terminate sandbox manually in E2B/Daytona                                             |
| `LiveViewIngestLatencyHigh`     | **Warn/Page** | Ingest p95 > 200 ms for 5 m (warn) / > 500 ms for 5 m (page)                                  | Mimir                 | Check PostgreSQL row lock contention on `simulate_hosted_harness_job` / `attempt` and Redis latency                                     |
| `LiveViewSnapshotLatencyHigh`   | **Warn/Page** | Snapshot p95 > 300 ms for 5 m (warn) / > 1000 ms for 5 m (page)                               | Mimir                 | Check snapshot cache failure logs (`TBD: LV-B2`) and DB query plans on `simulate_hosted_harness_event`                                  |
| `LiveViewSchemaRejectionsHigh`  | **Warn**      | `event_payload_invalid` > 1% of ingested events over 10 m _(initial)_                         | PostgreSQL            | Inspect `rejection_message` sample; check for ALK contract drift                                                                        |
| `LiveViewWsAuthCloseSpike`      | **Warn**      | `close_code` in `4401`/`4403` > 20/min or > 5% of connects _(initial; `TBD: LV-B4` log name)_ | Loki / ingress        | Check JWT refresh, SAML guard, and workspace/org membership checks                                                                      |
| `LiveViewWsInternalErrors`      | **Page**      | Server-side WS error closes / access-check errors > 5 in 5 m (`TBD: LV-B4` log/code)          | Loki                  | Check DB connectivity and Channels Redis health; UI falls back to 3 s snapshot polling                                                  |
| `LiveViewWsPublishFailures`     | **Warn**      | Channel-layer WS publish failures > 0 sustained 5 m (`TBD: LV-B4` log name)                   | Loki                  | Inspect `CHANNEL_LAYERS` Redis; watch `/live/` polling load                                                                             |
| `LiveViewStalledRunsSpike`      | **Warn**      | > 5 active v1.4 attempts with `last_guest_event_at` gap > 60 s _(initial)_                    | PostgreSQL            | Check E2B/Daytona egress health and guest `outbound.py` flusher errors                                                                  |
| `LiveViewProviderPauseStorm`    | **Warn**      | > 5 distinct runs emit `provider_paused` for the same provider in 10 m _(initial)_            | PostgreSQL            | Check upstream Vapi/Retell status & concurrency quotas; verify queued calls hold rather than fail                                       |

---

## 5. Rollback Procedures

Always prefer the softest lever that stops customer impact.

| Lever                              | Effect                                                                                                      | DB rollback needed?               | Reversibility             |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------- | --------------------------------- | ------------------------- |
| **5.1 Flag kill switch**           | Disables `simulate.liveView` read paths globally or per org; restores legacy `RunDetail` UI; REST -> `404`  | **No**                            | Instant (one pod rollout) |
| **5.2 ALK template pin revert**    | New attempts boot previous certified E2B/Daytona image; stops new v1.4 emission; UI degrades to trial-level | **No**                            | Fast (pin PR revert)      |
| **5.3 Targeted Redis cache flush** | Clears stale snapshots or cached `listen_url` entries without touching sessions/Celery/Channels             | **No**                            | Instant (self-heals)      |
| **5.4 Backend image rollback**     | Restores previous Django image (only after 5.1, and after 5.2 if reverting `LV-B1`)                         | **No** (keep additive migrations) | Standard deploy rollback  |

### 5.1 Instant Kill Switch — Disable `simulate.liveView` (Zero DB Rollback)

Use this first for any UI regression, live read-model bug, WebSocket saturation,
or security containment event.

1. **Global disable:** update deployment env vars in affected region(s):

   ```sh
   SIMULATE_LIVE_VIEW_ENABLED=false
   SIMULATE_LIVE_VIEW_ORG_IDS=""
   ```

   _(For a single-org rollback during Phase 2, remove only that organization's
   UUID from `SIMULATE_LIVE_VIEW_ORG_IDS`.)_

2. **Roll web and ASGI/WebSocket deployments** so Django reloads settings on all
   pods.
3. **Why zero DB rollback is needed:**
   - All Live View migrations (`LV-B1`, `LV-B3`, `LV-B8`, `LV-B12`, `LV-B13`)
     are additive/nullable or defaulted.
   - Active runs keep executing and sealing result receipts normally; receipts
     remain the authoritative source for verdicts, evaluations, and billing.
   - Existing `RunDetail.jsx` pages revert to the legacy view as soon as
     `/api/capabilities/` refreshes (`allowed: false`).
4. **Verify kill switch took effect:**
   - `GET /api/capabilities/` returns `features["simulate.liveView"].allowed: false`.
   - `GET /simulate/v3/test-executions/<EXECUTION_ID>/live/` returns HTTP `404`
     with `{"code": "live_view_disabled"}`.
   - New WebSocket connections to `/ws/simulate/runs/<EXECUTION_ID>/` are
     rejected (`TBD: verify exact flag-off close code once LV-B4 merges`).
   - Public share link `GET /simulate/v3/shared-runs/<TOKEN>/` returns HTTP `404`.

#### In-flight v1.4 guests

`simulate.liveView` gates **read and UI paths only**. Guest event ingestion
(`POST /simulate/api/harness/attempts/<attempt_id>/events/` in
`futureagi/simulate/services/hosted_harness_ingestion.py`) is **not** gated by
the feature flag.

After flipping `simulate.liveView` off:

- Sandboxes already running on a v1.4 ALK runtime **continue posting**
  `heartbeat`, `scenario_turn`, `scenario_grading`, `provider_paused`,
  `provider_resumed`, and `call_monitor` events, and the platform **continues
  storing accepted events and caching ephemeral Vapi `listen_url` entries**
  until each trial completes or is cancelled.
- To stop v1.4 event emission and listen-URL caching for new runs, you must also
  execute **§5.2 (ALK template/snapshot pin revert)**.
- An already-running sandbox stops emitting only when its trials finish or the
  run is explicitly cancelled. If you are responding to a `listen_url`
  containment incident, revert the G3 pin and/or cancel the affected runs, flush
  the listen-URL cache (§5.3), and **flush it again once those runs drain** so
  in-flight guests cannot refill the cache after the initial flush.

### 5.2 ALK Sandbox Template / Snapshot Pin Revert (G3 Rollback)

Use this if a v1.4 ALK runtime causes sandbox boot regressions, turn-streaming
bugs, high guest memory/CPU, malformed event rejections, or when stopping v1.4
event emission during a containment incident.

1. Revert the `future-agi/deployment` pin PR to restore the prior known-good
   values for:
   - `ALK_E2B_TEMPLATE_REFERENCE` and `ALK_E2B_TEMPLATE_BUILD_ID`
   - `ALK_DAYTONA_SNAPSHOT` and `ALK_DAYTONA_SNAPSHOT_DIGEST` (if Daytona was
     bumped)
2. Roll the Temporal runner workers (`QUEUE_RUNNER`) and backend deployment so
   new attempts read the reverted pins.
3. **In-flight behavior:** currently running sandboxes finish on the previous
   container (unless explicitly cancelled); all newly launched attempts
   immediately boot the reverted runtime. Because `LV-B1` and the live read
   model remain compatible with pre-v1.4 guests (`T5`), no backend rollback is
   needed.
4. **Verify:** launch a smoke run and confirm
   `simulate_hosted_harness_attempt.snapshot_name` matches the reverted
   template/snapshot and Query 2.2 shows zero rejections.

> **Critical ordering warning:** Never roll back `LV-B1` (G2) while a v1.4 ALK
> template (G3) is still pinned in production. If you must revert backend
> ingestion, **always revert the G3 template pin first**, wait for active v1.4
> attempts to drain (or cancel them), and only then roll back backend pods.

### 5.3 Targeted Live View Redis Cache Flush (When Needed)

Live View stores ephemeral snapshot read-model entries (`LV-B2`) and ephemeral
Vapi listen URLs (`LV-B1` / `LV-B14`) in Django's default Redis cache
(`CACHES["default"]` in `futureagi/tfc/settings/settings.py`, using
`django_redis.cache.RedisCache` with `KEY_PREFIX="futureagi"`, version `1`,
producing Redis wire keys `futureagi:1:<django_cache_key>`).

| Purpose         | Django cache key prefix                              | Redis wire key pattern (`django-redis`)                       | TTL                                            |
| --------------- | ---------------------------------------------------- | ------------------------------------------------------------- | ---------------------------------------------- |
| Snapshot cache  | `TBD: fill in exact key prefix when LV-B2 merges`    | `futureagi:1:<LIVE_SNAPSHOT_KEY_PREFIX>:*` (`TBD: LV-B2`)     | `TBD: fill in exact TTLs when LV-B2 merges`    |
| Vapi listen URL | `TBD: fill in exact key prefix when LV-B1/B14 merge` | `futureagi:1:<LISTEN_URL_KEY_PREFIX>:*` (`TBD: LV-B1/LV-B14`) | <= 3600 s, capped to call length (contract §7) |

> **Safety rules:**
>
> - **NEVER run `FLUSHDB` or `FLUSHALL`:** Redis is shared with sessions, rate
>   limits, Celery, and Django Channels.
> - **NEVER run `KEYS` in production:** `KEYS` blocks the single-threaded Redis
>   event loop. Always use non-blocking `SCAN` + `UNLINK`.

**Option A — Invalidate a single run via Django management shell (`TBD: fill in
exact helper imports when LV-B1, LV-B2, and LV-B14 merge`):**

Once `LV-B1`/`LV-B2`/`LV-B14` merge, populate this snippet with the merged
snapshot-invalidation helper and job listen-URL cleanup helper keyed by
`HostedHarnessJob.test_execution_id` (`<EXECUTION_ID>`).

**Option B — Non-blocking Redis `SCAN` + `UNLINK` (all Live View keys or one
run):**

```sh
# Replace <REDIS_URL> with the region's REDIS_CACHE_URL (TLS/auth flags as required).
# TBD: replace <LIVE_SNAPSHOT_KEY_PREFIX> and <LISTEN_URL_KEY_PREFIX> with the exact
# prefixes merged in LV-B2 and LV-B1/LV-B14. Scope to one run by appending <EXECUTION_ID>*.

for pattern in \
  'futureagi:1:<LIVE_SNAPSHOT_KEY_PREFIX>:*' \
  'futureagi:1:<LISTEN_URL_KEY_PREFIX>:*'; do
  redis-cli -u "<REDIS_URL>" --scan --pattern "$pattern" \
    | xargs -r -n 100 redis-cli -u "<REDIS_URL>" UNLINK
done
```

Deleting snapshot keys is completely safe: the next `GET .../live/` rebuilds the
snapshot from PostgreSQL. Deleting cached listen-URL keys fails closed
(`listen.available = false`) without interrupting active voice calls.

### 5.4 Full Backend Release Rollback (Emergency Only)

Only required if a backend code defect affects core simulation ingestion or
execution outside the `simulate.liveView` flag boundary:

1. Execute **5.1** (disable `simulate.liveView`) immediately.
2. If rolling back prior to `LV-B1`, execute **5.2** (revert G3 ALK template
   pin) first and drain/cancel active v1.4 attempts so v1.4 events do not hit an
   older allow-list.
3. Deploy the previous certified backend image tag across web, ASGI, and Temporal
   workers.
4. **Do not run destructive reverse Django migrations during an incident:**
   additive columns and new Live View tables are safely ignored by older backend
   releases.

---

## 6. Incident Triage Quick Reference

| Symptom                                                   | Check first                                                                                                    | Immediate mitigation                                                                                                                                       |
| --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `event_type_unknown` alert fires                          | Compare running backend commit vs `LV-B1` in the alerting region; check `snapshot_name` in Query 2.2           | Deploy `LV-B1` to the lagging region OR revert the G3 ALK template pin (§5.2)                                                                              |
| Query 2.3 leak hit or WS redaction-guard alert            | Inspect `call_monitor` rows and recent deploys touching `hosted_harness_ingestion.py` / WS publisher           | Disable flag (§5.1), revert G3 pin (§5.2) or cancel affected Vapi runs, flush listen-URL cache (§5.3), then flush again once runs drain                    |
| WebSocket server errors or channel publish failures       | Check `CHANNEL_LAYERS` Redis health and DB connection pool; confirm `/live/` polling stays under 300 ms p95    | If `/live/` polling saturates DB, reduce blast radius by reverting to Phase 1 allowlist or turning flag off (§5.1)                                         |
| Widespread stalled-run banners (> 15 s gap)               | Run Section 4.3D SQL; check whether `platform_poll_heartbeat_at` is fresh while `last_guest_event_at` is stale | Investigate sandbox outbound HTTPS egress / E2B or Daytona networking; confirm guest is on v1.4 template                                                   |
| `cleanup_failed` > 30 min / cleanup retry cap alert fires | Run Section 4.3F SQL to pull `sandbox_ref` (`provider_ref`) and `attempt_id`                                   | Verify sandbox state in E2B/Daytona console and terminate manually if still alive; inspect Temporal cleanup activity logs (`service_name=~".*temporal.*"`) |
