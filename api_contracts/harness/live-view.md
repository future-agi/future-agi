# Simulation Live View — API & Realtime Contract (v1)

**Date:** 2026-12-04 · **Status:** FROZEN (Gate G1 — LV-03 / TH-12550)
**Companion contracts:** `api_contracts/harness/outbound-channels.md` (Outbound Vocabulary v1.4), `api_contracts/harness/frontend-hosted-runs.md`, `api_contracts/openapi/swagger.json`.

Changes to any path, field name, type, nullability, enum member, status code, or invariant after Gate G1 approval require a `kind: "contract"` review approved by Claude and Atharva.

---

## 1. Scope, Wire Rules, and Feature Flag

### Feature flag: `simulate.liveView`

- **Backend rollout settings:** `SIMULATE_LIVE_VIEW_ENABLED` (boolean, default `false`) and `SIMULATE_LIVE_VIEW_ORG_IDS` (comma-separated org UUID allowlist for phased rollout).
- **Capability surface:** `GET /api/capabilities/` exposes `features["simulate.liveView"] = {"display_name": "Simulation Live View", "allowed": bool, "reason_code": null, "requires_network": false, "oss_baseline": true}`.
- **Frontend check:** `useFeatureAllowed(CAPABILITY.SIMULATE_LIVE_VIEW)` (`frontend/src/hooks/useCapabilities.js`).
- **Fail-closed behavior:** when `simulate.liveView` is disabled for the caller's organization, the production run page (`RunDetail.jsx`) renders today's behavior unchanged, and every new Live View HTTP endpoint returns `404` (`code: "live_view_disabled"`).

### Wire & Scoping Rules

- **Casing:** `snake_case` everywhere on request and response wire JSON. Never invent camelCase aliases.
- **Auth & scoping:** all authenticated endpoints require `IsAuthenticated`, scope queries with `no_workspace_objects` + explicit organization and workspace checks (`scope_jobs` / `_execution_for_request`), allow viewers to read, and guard mutations with `@viewer_denied(...)`.
- **Exception:** `GET /simulate/v3/shared-runs/{token}/` is an unauthenticated (`AllowAny`) read-only public report route gated by an active, non-expired share token whose owning run's `organization` has `simulate.liveView` enabled (so share links work during phased `SIMULATE_LIVE_VIEW_ORG_IDS` rollout as well as global enablement; invalid, expired, revoked, or disabled-org tokens all return `404`).
- **Receipts are truth:** live events drive the live view only. Once a result receipt lands for a trial, it overrides any live projection for that trial, and that trial MUST never report `state: "running"`.
- **Derived status:** `run.status` is derived on read from job state + cancel/stop records + failure domain. Never introduce a parallel stored run state machine.
- **Guest liveness (`last_event_at`):** derived solely from guest-originated event ingestion (`HostedHarnessAttempt.last_guest_event_at`). The platform's 15 s sandbox poll MUST NEVER update `last_event_at`.
- **Same URL hand-off (D9):** live and finished views share `/dashboard/simulate/environments/:envId/runs/:testId/:executionId`. On terminal `run.status`, the client transitions in place to results without navigating or reloading.

### Stage Registry Mapping (D6–D8)

| `agent.type_stage`               | Connectors / Sources                                         | Notes                                                              |
| -------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------------ |
| `call`                           | `vapi`, `retell`, `livekit`, `phone`                         | Voice call player; Listen live supported via Vapi (`listen_url`) and additive LiveKit `call_monitor` (`provider="livekit"`, `room_name`, `livekit_url`) |
| `chat`                           | `github`, `archive`, `remote`, `hosted_agent`, `retell_chat` | Chat thread with inline tool calls; fallback for unknown connector |
| `tool_log`                       | `mcp_client`                                                 | Tabular tool-call log                                              |
| _(wrapped in participant lanes)_ | Any agent with `agent.multi_agent = true`                    | Worker lanes + handoff moments wrap the stage view above           |

Out of scope for v1: browser/computer-use stage, terminal stage, Bland voice, pre-run credit estimates, spend caps, new linked retry runs (D1 keeps resume-in-place via `rerun-calls` `unfinished_only: true`).

---

## 2. Canonical Enums

All backend serializers and frontend consumers reference named enums — never raw string literals.

| Enum                          | Values                                                                                                                                                                                                                                                                   |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `LiveRunStatus`               | `queued`, `running`, `stop_requested`, `stopped`, `stop_unconfirmed`, `cleanup_failed`, `completed`, `failed`, `interrupted`                                                                                                                                             |
| `LiveStageType`               | `call`, `chat`, `tool_log`                                                                                                                                                                                                                                               |
| `LiveAgentConnector`          | `livekit`, `vapi`, `retell`, `retell_chat`, `phone`, `auto`, `hosted_agent`, `mcp_client`, `remote`, `github`, `archive`                                                                                                                                                 |
| `LiveTrialState`              | `queued`, `running`, `grading`, `done`, `interrupted`, `not_started`                                                                                                                                                                                                     |
| `LiveTrialVerdict`            | `passed`, `failed`, `unmeasured` (or `null` when not yet `done`)                                                                                                                                                                                                         |
| `LiveListenUnavailableReason` | `provider_unsupported`, `not_connected`, `call_ended`, `expired`, `unavailable`                                                                                                                                                                                          |
| `LiveEpochStep`               | `variations`, `reproduce`, `diagnose`, `search`, `verify`                                                                                                                                                                                                                |
| `LiveTurnRole`                | `caller`, `agent`, `worker`, `system`                                                                                                                                                                                                                                    |
| `LiveToolCallStatus`          | `pending`, `ok`, `error`                                                                                                                                                                                                                                                 |
| `LiveViewEventType`           | `stage_changed`, `parallelism_degraded`, `world_unhealthy`, `scenario_started`, `scenario_retried`, `call_connected`, `heartbeat`, `scenario_turn`, `scenario_grading`, `provider_paused`, `provider_resumed`, `call_monitor`, `terminal` (`log` is explicitly excluded) |
| `LiveWsFrameType`             | `event`, `resync`                                                                                                                                                                                                                                                        |
| `RunSubmitOutcomeCode`        | `run_not_created`, `run_submit_unconfirmed`                                                                                                                                                                                                                              |
| `RunCostState`                | `provisional`, `final`                                                                                                                                                                                                                                                   |
| `RunCostNotInTotalStatus`     | `billed_by_provider`, `customer_hosted`, `pending`, `not_charged`                                                                                                                                                                                                        |
| `RunGroupMemberStatus`        | `queued`, `failed`                                                                                                                                                                                                                                                       |
| `ReadinessLineStatus`         | `supported`, `partial`, `blocked`, `unavailable`, `untested`, `stale`                                                                                                                                                                                                    |
| `FailureDomain`               | `agent`, `simulator`, `environment`, `connectivity`, `infrastructure`, `grading`, `platform_sync`, `artifact`                                                                                                                                                            |

Terminal `LiveRunStatus` values: `stopped`, `stop_unconfirmed`, `cleanup_failed`, `completed`, `failed`, `interrupted`.

---

## 3. Count & State Invariants (Tested)

Every snapshot (`GET .../live/`) and every run-group member summary MUST hold all four invariants:

1. `counts.done == counts.passed + counts.failed + counts.not_scored`
2. `counts.total == counts.queued + counts.running + counts.grading + counts.done + counts.interrupted + counts.not_started`
3. `critical.passed + critical.failed <= critical.total`
4. A trial whose result receipt has landed MUST NOT have `state == "running"`.
5. `trials[].verdict` MUST be non-null (`passed | failed | unmeasured`) if and only if `trials[].state == "done"`. Every non-`done` state (`queued`, `running`, `grading`, `interrupted`, `not_started`) MUST carry `verdict: null`.

### Non-Agent Failure & State Mapping Rule (Normative)

Every trial that is not a normal agent `passed` or `failed` outcome maps unambiguously across `state`, `verdict`, `counts`, `resume-plan`, and results:

| Outcome                                                                                                                                                          | `trials[].state` | `trials[].verdict`  | Counts bucket                        | Included in `resume-plan`? | Counted against agent / billed? |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- | ------------------- | ------------------------------------ | -------------------------- | ------------------------------- |
| Completed & scored (`passed` / `failed`)                                                                                                                         | `done`           | `passed` / `failed` | `counts.done` + `passed` / `failed`  | No                         | Yes                             |
| **Completed-but-unscorable** (verdict `unmeasured` / `inconclusive` / `no_score`, or `grading` / post-call `artifact` error after call)                          | `done`           | `unmeasured`        | `counts.done` + `counts.not_scored`  | No (call already finished) | No                              |
| **Did not complete** (user stop, `connectivity` / `infrastructure` / `environment` / `simulator` / `platform_sync` failure, unrecovered `provider_rate_limited`) | `interrupted`    | `null`              | `counts.interrupted` (not in `done`) | **Yes**                    | No                              |
| **Never started** (run stopped or terminated before trial began)                                                                                                 | `not_started`    | `null`              | `counts.not_started` (not in `done`) | **Yes**                    | No                              |

---

## 4. Read API (behind `simulate.liveView`)

All run-scoped endpoints live under `/simulate/v3/test-executions/{test_execution_id}/`, matching `views/run_results_v3.py`.

### 4.1 Live Run Snapshot

`GET /simulate/v3/test-executions/{test_execution_id}/live/`
`operation_id`: `simulate_v3_test_execution_live`

Response `200` (`LiveRunSnapshotSerializer`):

```json
{
  "cursor": "18",
  "server_now": "2026-12-04T10:15:30.000Z",
  "run": {
    "test_execution_id": "11111111-1111-4111-8111-111111111111",
    "run_test_id": "22222222-2222-4222-8222-222222222222",
    "environment_id": "33333333-3333-4333-8333-333333333333",
    "ordinal": 3,
    "status": "running",
    "started_at": "2026-12-04T10:12:00.000Z",
    "ended_at": null,
    "last_event_at": "2026-12-04T10:15:27.000Z",
    "agent": {
      "type_stage": "call",
      "connector": "vapi",
      "provider": "vapi",
      "multi_agent": false
    },
    "versions": {
      "agent_label": "v4",
      "environment_label": "v2",
      "suite_label": "v7"
    },
    "counts": {
      "total": 4,
      "queued": 1,
      "running": 1,
      "grading": 0,
      "done": 2,
      "passed": 1,
      "failed": 1,
      "not_scored": 0,
      "interrupted": 0,
      "not_started": 0
    },
    "critical": {
      "total": 2,
      "passed": 1,
      "failed": 0
    },
    "pause": null,
    "stop": null,
    "stops": [],
    "resume": {
      "resumable": false,
      "finished": null,
      "unfinished": null,
      "history": []
    },
    "epoch": null,
    "group": null,
    "listen_live": {
      "available": true,
      "reason": null
    }
  },
  "trials": [
    {
      "call_execution_id": "44444444-4444-4444-8444-444444444444",
      "scenario_id": "55555555-5555-4555-8555-555555555555",
      "scenario_key": "billing-refund-eligible__t1",
      "scenario_name": "Eligible refund request",
      "persona_label": "Calm returning customer",
      "trial_index": 1,
      "critical": true,
      "state": "done",
      "verdict": "passed",
      "ended_reason": null,
      "started_at": "2026-12-04T10:12:04.000Z",
      "ended_at": "2026-12-04T10:13:10.000Z",
      "turn_count": 6
    }
  ]
}
```

Field notes:

- `cursor`: string form of the highest platform-assigned per-run live-view sequence number included in the snapshot (`str(seq)`, or `""` before any live-view event has been recorded). Clients treat `cursor` as an opaque string verbatim when passing `?after=<cursor>`.
- `trials`: ordered in suite/trial order and bounded to **at most 500 trials per run in v1** (`MAX_LIVE_VIEW_TRIALS = 500`, matching the v1 run cap and verified at max scale by `LV-Q4`). Every row obeys the §3 `state` ↔ `verdict` rule (`verdict` non-null iff `state == "done"`).
- `run.stop`: existing `RunStopSerializer` shape (`status`, `kind`, `provider`, `requested_at`, `confirmed_at`, `confirmed_by`, `reason`, `check_window_minutes`, `cleanup_grace_minutes`) or `null`.
- `run.stops`: list of `RunStopSerializer` ordered newest first; survives resume and subsequent stops.
- `run.resume`: existing `RunResumeSerializer` shape (`resumable`, `finished`, `unfinished`, `history`).
- `run.pause`: `{"provider", "status_code", "retry_after_s", "since"}` while a provider pause is active, else `null`. Auto-clears if no `provider_resumed` arrives after `retry_after_s * 3`.
- `run.epoch`: `{"fix_run_id", "issue_id", "step", "url"}` when this execution is linked to an Epoch (`fix_run`), else `null`.
- `run.group`: `{"id", "member_count", "position"}` (1-based `position`) when created via a Run Group, else `null`.
- `trials[].ended_reason`: `{"code", "domain", "text"}` mapped to plain-English user wording (never raw internal codes alone), or `null` when normal/in-progress.

### 4.2 Live Events (Cursor Catch-Up)

`GET /simulate/v3/test-executions/{test_execution_id}/live/events/?after=<cursor>&limit=200&scenario_key=<optional>`
`operation_id`: `simulate_v3_test_execution_live_events`

Query parameters (`LiveRunEventsQuerySerializer`):

- `after` (string, optional): opaque cursor returned by `/live/` or a previous `/live/events/` call (`str(seq)` on the wire; clients treat it as an opaque string verbatim).
- `limit` (integer, optional, default `200`, min `1`, max `500`): max events returned in ascending `seq` order.
- `scenario_key` (string, optional): filter events for a single trial `scenario_key`.

Response `200` (`LiveRunEventsResponseSerializer`):

```json
{
  "events": [
    {
      "seq": 19,
      "type": "scenario_turn",
      "at": "2026-12-04T10:15:31.200Z",
      "scenario_key": "cancel-subscription__t1",
      "payload": { "...": "..." }
    }
  ],
  "cursor": "19",
  "has_more": false
}
```

Rules:

- **Contiguous platform-assigned `seq`:** `seq` is a **1-based per-run counter assigned by the platform inside the event-ingest transaction** (using a row-locked counter via `select_for_update` on the run/job) and is **strictly contiguous across `LiveViewEventType` events** (`1, 2, 3, ...`), spanning retries and resumes on the same run. It is NEVER copied from the guest's per-attempt `sequence` (which has gaps because `log` events are excluded and restarts from `1` on each attempt).
- **Cursor representation:** `cursor` is `str(seq)` of the last event in the stream/page (or `""` when empty). Clients still treat `cursor` as an opaque string verbatim when calling `?after=<cursor>`.
- Only `LiveViewEventType` events are returned; `log` events are excluded.
- `call_monitor` events returned here NEVER contain `listen_url`, `room_name`, or `livekit_url` (stored/served redacted: `{scenario_key, provider, expires_at, redacted: true}`; inbound guest events accept either `provider="vapi"` with `listen_url` or additive `provider="livekit"` with `room_name` + `livekit_url`).

### 4.3 Per-Trial Live Evidence

`GET /simulate/v3/test-executions/{test_execution_id}/live/trials/{call_execution_id}/`
`operation_id`: `simulate_v3_test_execution_live_trial`

Response `200` (`LiveTrialEvidenceResponseSerializer`):

```json
{
  "turns": ["...scenario_turn payloads in ascending turn order..."],
  "subgoals": [
    {
      "name": "Verify account ownership",
      "passed": true,
      "result": "passed",
      "reason": null,
      "judged": false
    }
  ],
  "evals": [
    {
      "id": "eval-1",
      "name": "Policy adherence",
      "kind": "metric",
      "score": 0.92,
      "passed": true,
      "reason": "Followed refund rules.",
      "status": "succeeded",
      "required": true
    }
  ],
  "recording": {
    "combined_url": "https://storage.example/recordings/combined.mp4",
    "stereo_url": null,
    "customer_url": null,
    "assistant_url": null,
    "duration_ms": 66000
  },
  "listen": {
    "available": false,
    "url": null,
    "reason": "call_ended"
  },
  "final": true
}
```

Rules:

- While the trial is active (`final: false`), `turns` come from ingested `scenario_turn` events, `recording` is `null`, and `listen` carries either `{available: true, mode: "vapi_ws", provider: "vapi", url: "wss://...", expires_at}` (from Vapi `call_monitor` with `listen_url`) or `{available: true, mode: "livekit", provider: "livekit", livekit_url: "wss://...", livekit_token: "<short-lived hidden viewer JWT>", expires_at}` (from additive LiveKit `call_monitor` with `provider="livekit"`, `room_name`, `livekit_url`) ONLY for authenticated workspace members on a connected call whose cached monitor has not expired.
- Once the result receipt lands (`final: true`), `turns` are projected from the receipt transcript (overriding live events), `subgoals`/`evals`/`recording` populate as available, and `listen` becomes `{available: false, url: null, reason: "call_ended"}`.

---

## 5. WebSocket Push Protocol

- **Route:** `ws(s)://<host>/ws/simulate/runs/{test_execution_id}/?token=<jwt>` (registered in `futureagi/sockets/routing.py`).
- **Auth & scoping:** identical JWT verification, organization/workspace scoping, and SAML/membership revalidation as `SimulationUpdateConsumer`. Unauthorized/forbidden sockets close with `4401`/`4403`/`1008` (no client retry).
- **Channel group:** `run-live-{test_execution_id}`. Published from event/receipt ingestion inside `transaction.on_commit`.
- **Direction:** server-to-client push only; client sends only transport pings (never application frames).
- **Push is an accelerator, not the source of truth:** because `seq` is a platform-assigned per-run counter that is strictly contiguous across `LiveViewEventType` (§4.2), gap detection is exact: on initial connect, reconnect, sequence gap (`frame.seq > last_seq + 1`), or `{"type": "resync"}`, the client fetches `GET .../live/events/?after=<cursor>` (passing `cursor = str(last_seq)` verbatim, or `GET .../live/` if no cursor). If the socket cannot connect, the client falls back to polling `GET .../live/` every 3 s.

Server frames:

- Event frame (`LiveWsEventFrameSerializer`):
  ```json
  {
    "type": "event",
    "seq": 19,
    "event": {
      "seq": 19,
      "type": "scenario_turn",
      "at": "2026-12-04T10:15:31.200Z",
      "scenario_key": "cancel-subscription__t1",
      "payload": {}
    }
  }
  ```
- Resync frame (`LiveWsResyncFrameSerializer`):
  ```json
  {
    "type": "resync"
  }
  ```

---

## 6. Write & Supporting Endpoints

### 6.1 Run Submit Outcomes (`POST /simulate/api/harness-environments/{id}/run/` — extended)

Header: `Idempotency-Key` (required).

**Discriminating HTTP `202` responses:** both a confirmed run creation and an unconfirmed dispatch timeout return HTTP `202` with the same `HarnessRunSubmitResponse` schema: the existing created-run payload plus two optional fields. Clients MUST discriminate between them by checking `body.code === "run_submit_unconfirmed"` (confirmed payloads do not set `code`). The change is additive, so clients that ignore `code` keep reading every field they read before.

- **`202` confirmed (`HarnessRunSubmitResponseSerializer`, no `code`):** unchanged existing payload with `environment_id`, `job_id`, `run_id`, `run_test_id`, `test_execution_id`, `scenario_count`, `trials`, `total_calls`, `state`, `stage`, `max_credits`, `versions`, `warnings`, `selection`.
- **`202` unconfirmed (`RunSubmitUnconfirmedSerializer`):** returned when downstream workflow dispatch timed out and outcome is unknown. Rows stay committed, so the body is the same full created-run payload plus `code: "run_submit_unconfirmed"` and `idempotency_key`; client disables Run and offers "Find submitted run" via §6.2:
  ```json
  {
    "environment_id": "33333333-3333-4333-8333-333333333333",
    "job_id": "99999999-9999-4999-8999-999999999999",
    "run_id": "99999999-9999-4999-8999-999999999998",
    "run_test_id": "22222222-2222-4222-8222-222222222222",
    "test_execution_id": "11111111-1111-4111-8111-111111111111",
    "scenario_count": 4,
    "trials": 1,
    "total_calls": 4,
    "state": "queued",
    "stage": "queued",
    "max_credits": null,
    "versions": {"agent": {"id": "…", "label": "v4"}, "environment": {"id": "…", "label": "v2"}, "suite": {"id": "…", "label": "v7"}, "split": null, "locked_version": null},
    "warnings": [],
    "selection": null,
    "code": "run_submit_unconfirmed",
    "idempotency_key": "idem-key-123"
  }
  ```
- **`503` not created (`RunNotCreatedErrorSerializer`):** returned when the scheduler refused before any workflow started. Compensating cleanup deletes rows created in the request, releases the idempotency key for reuse, and charges nothing:
  ```json
  {
    "code": "run_not_created",
    "detail": "The scheduler was unavailable before your run started. Nothing was charged."
  }
  ```

### 6.2 Find Submitted Run by Idempotency Key (new)

`GET /simulate/api/harness-environments/{id}/runs/by-idempotency-key/?key=<idempotency_key>`
`operation_id`: `simulate_api_harness_environments_runs_by_idempotency_key`

- `200` (`RunByIdempotencyKeyResponseSerializer`): `{"run_test_id", "test_execution_id", "status"}` (`status` ∈ `LiveRunStatus`).
- `404`: no run found for that `(organization, environment_id, key)`.

### 6.3 Cancel Run (`POST /simulate/test-executions/{test_execution_id}/cancel/` — unchanged contract)

Unchanged request/response contract. Backend persists a separate stop record per stop (`RunStopRecord`) so `run.stops[]` history survives resume and repeated stops.

### 6.4 Resume Plan (new)

`GET /simulate/v3/test-executions/{test_execution_id}/resume-plan/`
`operation_id`: `simulate_v3_test_execution_resume_plan`

Powers the "Retry N interrupted" confirm dialog (D1: resume in place via existing `POST /simulate/test-executions/{test_execution_id}/rerun-calls/` with `{"rerun_type": "call_and_eval", "unfinished_only": true}`).

Inclusion rule (§3): `unfinished[]` contains ONLY trials in `state ∈ {"interrupted", "not_started"}` (did not complete or never started). Completed-but-unscorable trials (`state: "done"`, `verdict: "unmeasured"`, counted in `counts.not_scored`) are counted in `finished_count` and are NEVER placed in `unfinished[]`.

Response `200` (`RunResumePlanResponseSerializer`):

```json
{
  "unfinished": [
    {
      "scenario_key": "cancel-subscription__t1",
      "scenario_name": "Cancel annual subscription",
      "trial_index": 1
    }
  ],
  "finished_count": 51,
  "external_action_tools": ["send_refund_email"]
}
```

### 6.5 Run Cost (new, D5 actuals only)

`GET /simulate/v3/test-executions/{test_execution_id}/cost/`
`operation_id`: `simulate_v3_test_execution_cost`

Actuals only (no pre-run estimate, no spend cap). `state` is `"provisional"` until `usage_sealed_at` is set and no provider usage is pending, then `"final"`. Sum of `by_action[].credits` equals `credits_total` (within floating-point tolerance).

Response `200` (`RunCostResponseSerializer`):

```json
{
  "credits_total": 14.5,
  "state": "provisional",
  "final_reason": "Waiting for usage seal after sandbox cleanup.",
  "by_action": [
    {
      "action": "voice_call",
      "quantity": 52,
      "unit": "minutes",
      "rate": 0.25,
      "credits": 13.0,
      "share": 0.8966
    },
    {
      "action": "grading",
      "quantity": 52,
      "unit": "trials",
      "rate": 0.0288,
      "credits": 1.5,
      "share": 0.1034
    }
  ],
  "not_in_total": [
    {
      "item": "Vapi call minutes (customer account)",
      "status": "billed_by_provider",
      "amount": 52.0,
      "currency": "USD"
    }
  ],
  "history": [
    {
      "at": "2026-12-04T10:15:30.000Z",
      "event": "52 trials metered",
      "credits": 14.5
    }
  ]
}
```

### 6.6 Run Groups (new, D8)

- **Create:** `POST /simulate/api/run-groups/` (header `Idempotency-Key` required, `@viewer_denied`)
  `operation_id`: `simulate_api_run_groups_create`
  - Request (`SimulationRunGroupCreateRequestSerializer`): `environment_ids` (1–20 UUIDs) + same optional run options as `HarnessRunCreateSerializer` (`scenario_ids`, `split`, `trials`, `seed`, `agent_version_id`, `environment_version_id`, `suite_version_id`).
  - Response `202` (`SimulationRunGroupCreateResponseSerializer`): `{"group_id", "runs": [{"environment_id", "run_test_id", "test_execution_id", "status", "error"}]}`. Partial failures are reported per member (`status: "failed"`, `run_test_id: null`, `test_execution_id: null`, `error: {code, message}`); healthy members proceed.
- **Read:** `GET /simulate/api/run-groups/{group_id}/`
  `operation_id`: `simulate_api_run_groups_retrieve`
  - Response `200` (`SimulationRunGroupDetailResponseSerializer`): `{"group_id", "created_at", "member_count", "members": [{"environment_id", "environment_name", "position", "run_test_id", "test_execution_id", "status", "counts", "error"}]}`.

### 6.7 Run Share Link (new, D8)

- **Create/Refresh:** `POST /simulate/v3/test-executions/{test_execution_id}/share/` (`@viewer_denied`)
  `operation_id`: `simulate_v3_test_execution_share_create`
  - Request (`RunShareCreateRequestSerializer`): `{"expires_in_days": int | null}` (1–365 or null).
  - Response `201` (`RunShareResponseSerializer`): `{"token", "url", "expires_at", "created_at"}`. Refused (`409`) while run is still active.
- **Read current share:** `GET /simulate/v3/test-executions/{test_execution_id}/share/`
  `operation_id`: `simulate_v3_test_execution_share_retrieve`
  - Response `200` (`RunShareResponseSerializer`) or `404` if no active share link exists.
- **Revoke:** `DELETE /simulate/v3/test-executions/{test_execution_id}/share/` (`@viewer_denied`)
  `operation_id`: `simulate_v3_test_execution_share_revoke`
  - Response `204` No Content.
- **Public read-only report:** `GET /simulate/v3/shared-runs/{token}/` (`AllowAny`)
  `operation_id`: `simulate_v3_shared_run_retrieve`
  - Feature-flag gating: resolves the owning `TestExecution.organization` from `token` before checking `live_view_enabled(org=execution.organization)` so share links work during org-allowlist rollout (`SIMULATE_LIVE_VIEW_ORG_IDS`). Invalid, expired, revoked, or disabled-org tokens all return `404`.
  - Response `200` (`SharedRunReportResponseSerializer`): finished results only (`test_execution_id`, `environment_name`, `ordinal`, `status`, `started_at`, `ended_at`, `versions`, `counts`, `critical`, `stops`, `trials` [max 500 in v1], `shared_at`, `expires_at`).
  - **Security invariant:** NEVER exposes `listen_live`, `listen`, `listen_url`, `livekit_url`, `livekit_token`, `room_name`, secrets, credentials, internal job payloads, or mutation controls (Stop / Run again / Retry). Revoked or expired tokens return `404`.

### 6.8 Run Plan Additions (`GET /simulate/api/harness-environments/{id}/run-plan/` — extended)

- Optional query param added to `HarnessRunPlanQuerySerializer`: `trials` (integer `1..20`, default `1`).
- Additive response fields on `HarnessRunPlanSerializer`:
  - `conversations` (integer ≥ 0): runnable scenarios × `trials`.
  - `readiness_lines`: `[{"check", "status", "detail"}]` from the readiness catalogue (`start`, `message`, `continuity`, `tool_discovery`, `tool_routing`, `state`, `reset`, `cancel`, etc.; `status` ∈ `ReadinessLineStatus`).
  - `blockers`: `[{"code", "field", "message", "fix"}]` from ALK preflight codes (e.g. `runtime_native_command_missing` → `field: "start_command"`, `continuity_session_id_missing` → `field: "session_id"`, `target_runtime_configuration_missing`, `engine_unsupported`, `runtime_unsupported`).

---

## 7. Security & Privacy Rules (Normative)

1. **Live monitor containment (`listen_url` / LiveKit `room_name` + `livekit_url` + viewer token):** capability URLs and LiveKit monitor handles are cached in Redis only (TTL ≤ call length, max 3600 s), deleted on trial end/cancel, redacted before DB write on `HostedHarnessEvent`, and NEVER written to logs, Sentry, `/live/events/`, WebSocket frames, or share responses.
2. **Public share containment:** `GET /simulate/v3/shared-runs/{token}/` renders finished results only, contains no PII beyond what results already display, no listen URLs, no secrets, and no mutating actions.
3. **Org & workspace isolation:** every authenticated REST endpoint and the WebSocket consumer enforce organization + workspace membership checks; viewers may read live views and cost/resume-plan but cannot start runs, stop runs, create run groups, or create/revoke share links.
4. **Failure honesty:** per §3, completed-but-unscorable trials map to `state: "done"`, `verdict: "unmeasured"` (`counts.not_scored`, not resumable); incomplete non-agent failures (stop, `connectivity` / `infrastructure` / `environment` / `simulator` / `platform_sync`, and unrecovered `provider_rate_limited`) map to `state: "interrupted"`, `verdict: null` (`counts.interrupted`, resumable); never-started trials map to `state: "not_started"`, `verdict: null` (`counts.not_started`, resumable). All non-agent failures carry clear plain-English `ended_reason.text` and are never billed or counted against the agent.
