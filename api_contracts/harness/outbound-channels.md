# Outbound Channels Contract (v1.5)

**Date:** 2026-12-12 · **Status:** FROZEN — conform, don't redesign
**Owners / defects:** Khushal (guest emitters) ↔ Azain (platform ingestion).
**Pinned against:** seam contract ≥ v1.5.
**Changelog:** 1.5 (2026-12-12) — Artifact budget is now **per attempt** (re-run,
resume, and infrastructure retry each start fresh), with a protected evidence
share (`job.artifacts.protected_evidence_bytes`, optional; defaults to 0 when
absent) reserved for `build`, `transcript`, `tool_trace`, `world_state`,
`result`, and `log`. Artifact `kind` vocabulary synced to Platform's accepted
kinds (adding `recording_video`, `visual_timeline`, `screenshot`, `cua_guards`,
`rlds_trajectory`, `world_state`, and Platform-accepted `video`).
**Changelog:** 1.4-live-view (2026-12-04, LV-03 / TH-12550) — Outbound vocabulary v1.4 live-view extension: added six new event types (`heartbeat`, `scenario_turn`, `scenario_grading`, `provider_paused`, `provider_resumed`, `call_monitor`) with normative JSON Schemas, extended `call_connected` coverage to `phone` and `livekit` call paths, added `provider_rate_limited` failure code (domain `connectivity`, not billed), and aligned `FailureDomain` with `artifact` already accepted by platform ingestion. Companion contract: `api_contracts/harness/live-view.md`.
1.4 (2026-08-25) — `baseline_frozen` cardinality pinned:
one event per store (multi-store bundles were ambiguous). Terminal/fence
ordering clarified: "fenced never emits a terminal" means fenced before
the terminal was delivered; a fence arriving after the delivered
terminal (e.g. on the manifest push) does not retract it — guest still
exits 3, platform keeps the terminal, gateway's superseded record wins.
Scenarios channel: transport is owned here, but the provision/begin BODY
schema + paths are the Scenario Generation Contract's (Karthik) —
unpublished, flagged by three independent implementations, must land
before integration.
1.3 (2026-08-25) — Authentication: capabilities-file
rejection table added (the file's failure vocabulary had no owner — a
guest that cannot load capabilities has no channel and can only signal
via exit code); canonicalization: `allow_nan=False` made explicit (NaN /
Infinity are not RFC 8259 — the emitter pre-checks and fails typed);
events: guest treats `acked_through_sequence` as untrusted — values
outside `[watermark, next_sequence)` are rejected locally, never applied.
1.2 (2026-08-24) — one-receipt-per-scenario rule, budget as
upload admission, attempt registration + cancel signal (spine-paired),
job-scoped pre-allocation, watermark semantics, duration_ms, error-map
holes, kind additions, manifest digest scope, skipped/errored bodies.
1.1, 1.0 — superseded.

The three channels the guest uses to report to the platform: **events**,
**result receipts**, **artifacts**. All traffic is outbound HTTPS; the
platform never calls in. Guest claims are evidence, not authority — the
platform's finalizer decides terminal truth.

## Shared vocabulary (inline, so this file is standalone)

`FailureDomain`: `agent` · `simulator` · `environment` · `connectivity` ·
`infrastructure` · `grading` · `platform_sync` · `artifact`.

`HarnessStage`: `queued`, `acquiring_source`, `understanding_agent`,
`generating_environment`, `building_environment`, `validating_environment`,
`generating_data`, `generating_scenarios`, `validating_scenarios`,
`connecting_agent`, `running`, `grading`, `uploading_artifacts`,
`cleaning_up`, and the terminal three: `completed`, `failed`, `canceled`.

**Canonicalization (every digest in this file):** serialize with Python
`json.dumps(value, sort_keys=True, separators=(",", ":"),
ensure_ascii=False)`, encode UTF-8, sha256 — and `allow_nan=False`: for
valid input the bytes are identical, and NaN/Infinity (not RFC 8259) fail
typed at the emitter instead of producing unparseable bytes (v1.3).
Scopes: event digest = the
`payload` object; receipt digest and manifest digest = the whole object
with the `digest` key absent. Fields marked "always present" are emitted
as `null` when unknown — absent and `null` are different bytes. Serialize
once, spool the bytes, re-send verbatim; never re-serialize on retry. The
platform verifies receipt and manifest digests; event digests MAY be
verified; mismatch → `422 digest_mismatch`.

**Timestamps:** RFC 3339, UTC, `Z`, millisecond precision; display-only
and non-authoritative (the platform stamps `received_at`; ordering is by
`(attempt_number, sequence)`). Durations cross as explicit
monotonically-measured `*_ms` integer fields, never derived from
timestamps.

**Error responses:** every 4xx/5xx body is
`{"error": "<code>", "message": "...", "retryable": bool}`. Guest
behavior by status: `401` (expired) / `403` (fence, scope, mismatch) →
stop emitting, exit code 3 (spine §0.6 — superseded, never an infra
retry); `400`/`409`/`422` → permanent for that item: surface via a `log`
event (level `error`) and continue; `404` → retry 3× then treat the
channel as failed and finalize `platform_sync`; `413
artifact_budget_exceeded` → stop uploading non-reserved kinds, log,
continue the run; `429` → honor `Retry-After`; `5xx`/network → retry
with backoff (base `retry.initial_backoff_seconds`, cap
`retry.max_backoff_seconds`, full jitter). **Catch-all: any unlisted 4xx
is permanent for that item.** Emission is an async flusher over the
fsync-first local spool — it never blocks the call loop.

## Authentication — `/run/futureagi/capabilities.json`

The gateway **registers the attempt with the platform before creating the
sandbox** (spine §0 step 2a): the platform mints the token and records
`(organization, job_id, attempt_id, attempt_number, fence, expires_at)` —
that row is what ingestion validates bearers and fences against. The
gateway then uploads this file: owner `svc-control`, mode 0600, loaded
into memory at emitter startup and unlinked; never placed in any customer
process's environment or argv.

```json
{
  "schema_version": "futureagi.harness-capabilities.v1",
  "job_id": "uuid",
  "attempt_id": "uuid",
  "attempt_number": 1,
  "fence": "opaque-string",
  "expires_at": "2026-08-25T12:00:00.000Z",
  "token": "bearer",
  "endpoints": {
    "events": "https://<platform>/simulate/api/harness/attempts/<attempt_id>/events/",
    "results": "https://<platform>/simulate/api/harness/attempts/<attempt_id>/results/",
    "artifacts": "https://<platform>/simulate/api/harness/attempts/<attempt_id>/artifacts/",
    "scenarios": "https://<platform>/simulate/api/harness/attempts/<attempt_id>/scenarios/"
  }
}
```

- Every request: `Authorization: Bearer <token>` +
  `X-Harness-Fence: <fence>`.
- **Token lifecycle:** valid for this attempt until `expires_at`; NOT
  one-use — it authenticates every request the attempt makes; never
  replayable into another attempt. The gateway MUST set
  `expires_at ≥ sandbox TTL + flush window (120s) + 300s`.
- **Every `endpoints.*` value ends with `/`; the guest concatenates,
  never path-joins.**
- **Scope:** append/upload/submit on the four endpoints; the `scenarios`
  provision/begin responses are the only reads; no finalization.
- **Binding:** the token's attempt is authoritative; a body whose
  `job_id`/`attempt_id`/`attempt_number` disagrees → `403
attempt_mismatch`.
- **Supersession:** `attempt_number` (1-based, monotonic per job) appears
  here and on every event and receipt. A hosted rerun accepts call and
  scenario events only from its own attempt. Once the rerun is queued,
  writes from earlier attempts receive `409 attempt_superseded`, including
  while the next attempt is waiting to register.

**Scenario pre-allocation under hosted:** the guest performs the
provision call (Scenario Generation Contract §3) and the
execution-row pre-allocation (`start` + `batch`, the `platform.py::begin`
sequence) against `endpoints.scenarios` with this bearer —
`X-Api-Key`/`X-Secret-Key` are local-SDK-only. Response envelope is the
existing `{"result": {...}}`. Rules: **job-scoped and idempotent** — a
retried attempt re-reads the existing registration (matching
`scenario_key`s return their existing ids; it never creates a second
`RunTest`). A retried attempt also **reuses the prior attempt's sealed
scenario set** when its artifacts exist; it regenerates only if none were
sealed — `scenario_key` is thereby a stable cross-attempt identity.
**Cross-doc requirement (pending in Karthik's document):** each persona
entry in the provision payload carries `scenario_key`. Provision success
is a prerequisite for `running`; failure after retries fails the job in
`validating_scenarios`, domain `platform_sync`.

**Capabilities-file rejection table (v1.3; closed).** A guest that cannot
load `capabilities.json` has NO channel — no token, no endpoints — so it
cannot report its own failure: it exits non-zero (and not 3), which the
gateway records as an `infrastructure` failure in stage `queued` (this
turns spine §0 step 6's catch-all from an accident into the rule). No
event is emitted for any of these. Codes (typed on the guest's
`CapabilitiesError`):

| code                              | meaning                                                                                                                                         |
| --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `capabilities_file_missing`       | the gateway never performed spine §0 step 4                                                                                                     |
| `capabilities_file_unreadable`    | OS-level read failure (permission, IO)                                                                                                          |
| `capabilities_file_malformed`     | not parseable JSON, or not a JSON object                                                                                                        |
| `capabilities_field_invalid`      | a field fails schema validation (messages built from field paths only — never echo values: the file carries the bearer)                         |
| `capabilities_schema_unsupported` | `schema_version` this guest does not implement                                                                                                  |
| `capabilities_endpoint_invalid`   | an endpoint violates shape rules (e.g. trailing slash)                                                                                          |
| `capabilities_endpoint_insecure`  | a non-`https` endpoint (all traffic is outbound HTTPS)                                                                                          |
| `capabilities_expired`            | `expires_at` already past at load — an infrastructure fault, NOT a supersession; must not surface as exit 3                                     |
| `capabilities_attempt_mismatch`   | an endpoint's `<attempt_id>` path segment disagrees with the declared `attempt_id` — caught locally instead of as the platform's eventual `403` |

## Channel 1 — Events

`POST <endpoints.events>` with a batch (≤100 events, each `payload`
≤32 KB):

```json
{
  "schema_version": "futureagi.harness-event.v1",
  "events": [
    {
      "event_id": "event_<32hex-or-uuid>",
      "job_id": "uuid",
      "attempt_id": "uuid",
      "attempt_number": 1,
      "sequence": 17,
      "emitted_at": "2026-08-25T10:14:03.412Z",
      "stage": "running",
      "type": "scenario_started",
      "payload": {
        "scenario_key": "…",
        "world_index": 2,
        "scenario_attempt": 1
      },
      "digest": "sha256:<64-hex of canonical payload>"
    }
  ]
}
```

Response `200`:
`{ "acked_through_sequence": 17, "rejected": [ { "event_id": "…", "sequence": 5, "code": "…", "message": "…" } ] }`.
The guest treats `acked_through_sequence` as untrusted input: a value
below the current watermark or at/above the guest's next unallocated
sequence is rejected locally (typed error, watermark unchanged) — a
malformed ack must not be able to discard pending records (v1.3).

- `event_id`: opaque ≤64 chars, unique per attempt (`event_<32hex>` is
  legal; strict UUID not required).
- **Sequencing:** one allocator, one lock, assigned at spool append,
  contiguous from 1. The platform orders by `(attempt_number,
sequence)`; **the watermark is highest-processed** — accepted AND
  rejected sequences both advance it, so a rejected event closes its
  sequence and creates no gap. Genuine gaps (lost batches) are held up
  to 60s, then released and recorded.
- **Delivery:** at-least-once; dedupe on `event_id`; the guest advances
  its spool cursor through the watermark; a rejected event is dropped
  from the spool and its payload written to the artifact spool (`log`
  kind) — it is never re-emitted.
- **Event `type` vocabulary (closed; unknown → per-event rejection
  `event_type_unknown`):**
  - `stage_changed` `{from, to}` — `from` always present, `null` on the
    first transition; event-level `stage` equals `to`.
  - `parallelism_degraded` `{requested, effective, reason}` — `effective`
    `1..requested-1` (V1 emits 1); `reason` ∈
    `conformance_gate_failed | fixed_port`.
  - `baseline_frozen` `{inputs_digest, baseline_ref}` — the §5.3 build
    summary, structured. Cardinality: ONE event PER STORE — a bundle
    declaring several stores emits one `baseline_frozen` for each
    (`baseline_ref` identifies the store's baseline; consumers must not
    assume a single event per attempt) (v1.4).
  - `baseline_inputs_changed` `{previous_digest, current_digest}` —
    `previous_digest` always present, `null` when none.
  - `world_unhealthy` `{world_index, cause}` — `cause` free text ≤200.
  - `scenario_started` `{scenario_key, world_index, scenario_attempt}` —
    `scenario_attempt` ∈ {1, 2}.
  - `scenario_retried` `{scenario_key, from_world, to_world}`.
  - `call_connected` `{scenario_key, provider_call_id}`: emitted once a
    try's provider call is placed; both nonblank strings ≤255 chars, and
    `scenario_key` must be registered for the job (else per-event
    rejection `scenario_unknown`). A stopped run's provider calls are
    checked by these ids. **v1.4 coverage:** emitted immediately for
    `vapi`, `retell`, `phone`, and `livekit` call paths (previously Vapi
    web and Retell web only).
  - `heartbeat` `{active, queued}` — v1.4 live-view liveness signal (schema below).
  - `scenario_turn` `{scenario_key, turn, role, participant, start_ms, end_ms, text, truncated, interrupted, tool_calls, handoff}` — v1.4 per-turn live transcript/tool event (schema below).
  - `scenario_grading` `{scenario_key}` — v1.4 transition from active call to grading (schema below).
  - `provider_paused` `{provider, status_code, retry_after_s, queued}` — v1.4 provider 429/503 throttling pause (schema below).
  - `provider_resumed` `{provider}` — v1.4 provider throttling cleared (schema below).
  - `call_monitor` `{scenario_key, provider, listen_url, expires_at}` — v1.4 Vapi live-listen capability URL, redacted before DB storage (schema below).
  - `log` `{level, message}` — `level` ∈ `debug|info|warning|error`;
    truncated to fit with a trailing `…[truncated]` marker.
  - `terminal` `{stage, reason, failure, scenario_counts}` — exactly one
    per attempt, last emitted. `stage` ∈ the terminal three, equal to
    the event-level `stage`; `reason` ∈ `null | ttl_exceeded |
user_canceled` (a fenced attempt never emits a terminal event — it
    exits 3; ordering clarification, v1.4: "fenced" here means fenced
    BEFORE the terminal event was delivered — a fence that lands after
    the terminal is on the wire but before later traffic, e.g. the
    manifest push, does not retract the delivered terminal: the guest
    still exits 3, the platform keeps the terminal it accepted, and the
    gateway's superseded record wins for attempt bookkeeping);
    `failure` = `{domain, stage, code, message}` or null;
    `scenario_counts` `{passed, failed, errored, skipped}` (advisory —
    receipts are the truth).
- **Redaction (enforced before emit):** no secret values, no endpoint
  userinfo, no raw audio bytes; the emitter runs the same secret-content
  scan as the artifact sealer before emitting any event (including
  `scenario_turn.text`, `tool_calls[].args_preview`, and
  `tool_calls[].result_preview`). `call_monitor.listen_url` is a
  provider capability URL — see the v1.4 security rules below.

## Outbound Vocabulary v1.4 — Live View Events (FROZEN)

All six v1.4 event types travel inside the unchanged Channel 1 envelope
(`schema_version: "futureagi.harness-event.v1"`, `event_id`, `job_id`,
`attempt_id`, `attempt_number`, `sequence`, `emitted_at`, `stage`, `type`,
`payload`, `digest`), with batch size ≤ 100 and per-event `payload` ≤ 32 KB.

**Deployment ordering & forward compatibility (Gate G2 → G3):** platform
ingestion rejects unknown event types per event (`event_type_unknown`).
Platform ingestion MUST accept all six v1.4 event types before an ALK release
that emits them ships. Events remain best-effort: if an older platform rejects
a v1.4 event, the guest logs it and continues the run without failing trials.
To preserve forward compatibility on payload evolution, all v1.4 event payload
JSON Schemas set `"additionalProperties": true` so platform ingestion ignores
unknown additive fields (while still validating required fields, enum values,
bounds, and the 32 KB payload cap). Introducing any new field that platform or
UI behavior depends on still requires a `kind: "contract"` review and
platform-first deployment before ALK relies on it.

**Guest liveness rule:** every accepted guest event batch advances
`HostedHarnessAttempt.last_guest_event_at`. The platform's 15 s sandbox poll
MUST NEVER update `last_guest_event_at`.

### Summary table

| Type                          | Emitted                                                                             | Flush       |
| ----------------------------- | ----------------------------------------------------------------------------------- | ----------- |
| `heartbeat`                   | Every 5 s while the job runs, including during provisioning                         | Immediate   |
| `scenario_turn`               | After each completed turn (voice: utterance end; chat: each message)                | ≤ 2 s timer |
| `scenario_grading`            | When a trial's call has ended and grading starts                                    | Immediate   |
| `provider_paused`             | On a provider 429 or 503 that pauses new calls                                      | Immediate   |
| `provider_resumed`            | When calls resume after a provider pause                                            | Immediate   |
| `call_monitor`                | Right after `call_connected` when Vapi returns a `listenUrl`                        | Immediate   |
| `call_connected` _(extended)_ | Immediately when a trial's call connects on `vapi`, `retell`, `phone`, or `livekit` | Immediate   |

`scenario_key` in every per-trial event is the receipt's `scenario_key`
(`HostedHarnessExecution.execution_key`), never the authored scenario slug
when trials > 1.

### JSON Schema: `heartbeat`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://futureagi.com/schemas/harness/v1.4/events/heartbeat.json",
  "title": "AlkHeartbeatEventPayload",
  "type": "object",
  "additionalProperties": true,
  "required": ["active", "queued"],
  "properties": {
    "active": {
      "type": "array",
      "maxItems": 5000,
      "uniqueItems": true,
      "items": {
        "type": "string",
        "minLength": 1,
        "maxLength": 255
      },
      "description": "Execution scenario_key values currently active in the guest."
    },
    "queued": {
      "type": "integer",
      "minimum": 0,
      "description": "Number of trials still queued locally in the guest."
    }
  }
}
```

### JSON Schema: `scenario_turn`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://futureagi.com/schemas/harness/v1.4/events/scenario_turn.json",
  "title": "AlkScenarioTurnEventPayload",
  "type": "object",
  "additionalProperties": true,
  "required": [
    "scenario_key",
    "turn",
    "role",
    "participant",
    "start_ms",
    "end_ms",
    "text",
    "truncated",
    "interrupted",
    "tool_calls",
    "handoff"
  ],
  "properties": {
    "scenario_key": {
      "type": "string",
      "minLength": 1,
      "maxLength": 255,
      "description": "Trial execution_key matching the receipt's scenario_key."
    },
    "turn": {
      "type": "integer",
      "minimum": 0,
      "description": "Zero-based monotonic turn index within the trial."
    },
    "role": {
      "type": "string",
      "enum": ["caller", "agent", "worker", "system"],
      "description": "Speaker role for the turn."
    },
    "participant": {
      "type": "string",
      "maxLength": 120,
      "description": "Display name or participant identifier (e.g. caller, agent, worker id)."
    },
    "start_ms": {
      "type": "integer",
      "minimum": 0,
      "description": "Monotonic offset in milliseconds from trial call start when the turn began."
    },
    "end_ms": {
      "type": ["integer", "null"],
      "minimum": 0,
      "description": "Monotonic offset in milliseconds when the turn ended, or null if unknown."
    },
    "text": {
      "type": "string",
      "maxLength": 4000,
      "description": "Redacted utterance or message text, capped at 4000 characters."
    },
    "truncated": {
      "type": "boolean",
      "description": "True when text or any tool preview was truncated to stay within payload limits."
    },
    "interrupted": {
      "type": "boolean",
      "description": "True when the utterance was interrupted by barge-in or caller cut-in."
    },
    "tool_calls": {
      "type": "array",
      "maxItems": 100,
      "items": {
        "type": "object",
        "additionalProperties": true,
        "required": [
          "id",
          "name",
          "status",
          "latency_ms",
          "args_preview",
          "result_preview"
        ],
        "properties": {
          "id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128
          },
          "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": 255
          },
          "status": {
            "type": "string",
            "enum": ["pending", "ok", "error"]
          },
          "latency_ms": {
            "type": ["integer", "null"],
            "minimum": 0
          },
          "args_preview": {
            "type": "string",
            "maxLength": 500
          },
          "result_preview": {
            "type": "string",
            "maxLength": 500
          }
        }
      },
      "description": "Inline tool calls associated with this turn (empty array when none)."
    },
    "handoff": {
      "type": ["object", "null"],
      "additionalProperties": true,
      "required": ["from", "to"],
      "properties": {
        "from": {
          "type": "string",
          "minLength": 1,
          "maxLength": 120
        },
        "to": {
          "type": "string",
          "minLength": 1,
          "maxLength": 120
        }
      },
      "description": "Participant handoff triggered during this turn, or null."
    }
  }
}
```

### JSON Schema: `scenario_grading`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://futureagi.com/schemas/harness/v1.4/events/scenario_grading.json",
  "title": "AlkScenarioGradingEventPayload",
  "type": "object",
  "additionalProperties": true,
  "required": ["scenario_key"],
  "properties": {
    "scenario_key": {
      "type": "string",
      "minLength": 1,
      "maxLength": 255,
      "description": "Trial execution_key transitioning from active call to grading."
    }
  }
}
```

### JSON Schema: `provider_paused`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://futureagi.com/schemas/harness/v1.4/events/provider_paused.json",
  "title": "AlkProviderPausedEventPayload",
  "type": "object",
  "additionalProperties": true,
  "required": ["provider", "status_code", "retry_after_s", "queued"],
  "properties": {
    "provider": {
      "type": "string",
      "minLength": 1,
      "maxLength": 64,
      "description": "Voice or agent provider returning throttle responses (e.g. vapi, retell)."
    },
    "status_code": {
      "type": "integer",
      "enum": [429, 503],
      "description": "HTTP status code returned by the provider."
    },
    "retry_after_s": {
      "type": "integer",
      "minimum": 0,
      "maximum": 3600,
      "description": "Retry backoff in seconds derived from Retry-After or provider backoff policy."
    },
    "queued": {
      "type": "integer",
      "minimum": 0,
      "description": "Number of queued calls held while the provider pause is active."
    }
  }
}
```

### JSON Schema: `provider_resumed`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://futureagi.com/schemas/harness/v1.4/events/provider_resumed.json",
  "title": "AlkProviderResumedEventPayload",
  "type": "object",
  "additionalProperties": true,
  "required": ["provider"],
  "properties": {
    "provider": {
      "type": "string",
      "minLength": 1,
      "maxLength": 64,
      "description": "Provider whose pause has cleared."
    }
  }
}
```

### JSON Schema: `call_monitor`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://futureagi.com/schemas/harness/v1.4/events/call_monitor.json",
  "title": "AlkCallMonitorEventPayload",
  "type": "object",
  "additionalProperties": true,
  "required": ["scenario_key", "provider", "expires_at"],
  "properties": {
    "scenario_key": {
      "type": "string",
      "minLength": 1,
      "maxLength": 255,
      "description": "Trial execution_key for the live monitored call."
    },
    "provider": {
      "type": "string",
      "enum": ["vapi", "livekit"],
      "description": "Monitor provider (vapi for capability WebSocket passthrough, livekit for universal room subscribe)."
    },
    "listen_url": {
      "type": ["string", "null"],
      "format": "uri",
      "pattern": "^wss?://",
      "minLength": 1,
      "maxLength": 2048,
      "description": "Ephemeral capability WebSocket URL for Vapi live audio monitoring."
    },
    "room_name": {
      "type": ["string", "null"],
      "minLength": 1,
      "maxLength": 255,
      "description": "LiveKit room name for universal subscribe-only live audio monitoring."
    },
    "livekit_url": {
      "type": ["string", "null"],
      "format": "uri",
      "pattern": "^wss?://",
      "minLength": 1,
      "maxLength": 2048,
      "description": "LiveKit WebSocket server origin (ws:// or wss://) for universal live audio monitoring."
    },
    "expires_at": {
      "type": ["string", "null"],
      "format": "date-time",
      "description": "RFC 3339 UTC timestamp when the listen monitor expires, or null if tied to call lifetime."
    }
  },
  "oneOf": [
    {
      "required": ["listen_url"],
      "properties": {
        "provider": { "const": "vapi" },
        "listen_url": { "type": "string" },
        "room_name": { "type": "null" },
        "livekit_url": { "type": "null" }
      }
    },
    {
      "required": ["room_name", "livekit_url"],
      "properties": {
        "provider": { "const": "livekit" },
        "room_name": { "type": "string" },
        "livekit_url": { "type": "string" },
        "listen_url": { "type": "null" }
      }
    }
  ]
}
```

**`call_monitor` security rules (normative):**

- `listen_url` is a bearer capability URL. Platform ingestion MUST redact
  `listen_url` BEFORE persisting `HostedHarnessEvent.payload` to the database
  (persisted payload retains `{scenario_key, provider, expires_at, redacted: true}`
  and NEVER stores `listen_url` in clear).
- Platform stores the raw `listen_url` ONLY in ephemeral Redis cache with TTL
  capped to call length (max 3600 s), deleted immediately when the trial's
  receipt lands or the run stops.
- `listen_url` MUST NEVER appear in stored `HostedHarnessEvent` rows,
  application logs, Sentry breadcrumbs, `/live/events/`, WebSocket push
  frames, or public share payloads. It is served exclusively in
  `GET /simulate/v3/test-executions/{test_execution_id}/live/trials/{call_execution_id}/`
  under `listen.url` to authenticated workspace members with read access to
  the run.

### New ALK Failure Code (v1.4): `provider_rate_limited`

| Code                    | Domain         | Ownership                           | Billed | Retry / Resume                                                                                                                                                                                                                                              |
| ----------------------- | -------------- | ----------------------------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `provider_rate_limited` | `connectivity` | Platform / connectivity (not agent) | No     | Retried after `Retry-After`; queued calls hold; if unrecoverable, trial is `state: "interrupted"`, `verdict: null` (counted in `counts.interrupted`, never counted against agent or in `done`/`not_scored`) and eligible for Resume ("Retry N interrupted") |

`connectivity` is in `PLATFORM_FAILURE_DOMAINS` (`infrastructure`,
`connectivity`, `platform_sync`), so `provider_rate_limited` is never counted
as an agent failure and never billed.

**Cancellation signal (spine §0/§5):** the gateway writes
`/run/futureagi/cancel.json` `{"reason": "user_canceled" |
"ttl_exceeded"}` and then sends SIGTERM to the entrypoint; the guest
reads the reason for its terminal event. SIGTERM (or TTL) starts the
**120s flush window**; the gateway MUST NOT delete the sandbox before
the guest exits or the window elapses.

## Channel 2 — Result receipts

**At most one receipt per `scenario_key`, emitted only when the scenario
reaches its final local status** — after the single retry (if any)
resolves. The failed first try is recorded by `scenario_retried` /
`world_unhealthy` events, never by a receipt. `POST <endpoints.results>`:

```json
{
  "schema_version": "futureagi.harness-result.v1",
  "job_id": "uuid",
  "attempt_id": "uuid",
  "attempt_number": 1,
  "scenario_key": "suspended-account-blocked",
  "scenario_id": "<platform id from pre-allocation>",
  "scenario_attempt": 1,
  "world_index": 2,
  "status": "passed | failed | errored | skipped",
  "sub_goals": [{ "name": "…", "held": true, "reason": null, "judged": false }],
  "evaluations": [
    {
      "name": "customer_agent_task_completion",
      "kind": "metric",
      "score": 0.86,
      "reason": "…"
    },
    { "name": "…", "kind": "checkpoint", "passed": true, "reason": "…" }
  ],
  "call": {
    "started_at": "…",
    "ended_at": "…",
    "duration_ms": 184211,
    "turns": 5,
    "transcript_artifact": "sha256:<id> | null",
    "recording_artifacts": ["sha256:<id>"]
  },
  "failure": null,
  "digest": "sha256:<64-hex>"
}
```

- **Join:** `scenario_id` REQUIRED (pre-allocation is a prerequisite and
  idempotent across attempts, so key↔id is stable). The platform
  resolves attempt → job → run via the registration row; receipts never
  carry `run_id`.
- **Idempotency:** keyed `(job_id, scenario_key)`. Same key + digest →
  `200` duplicate. Same key, same attempt, different digest → `409
receipt_conflict` (platform keeps the first; guest logs, no retry).
  These receipt rules apply to the current attempt. Once a rerun is queued,
  an earlier attempt's receipt receives `409 attempt_superseded`.
- `status`: `passed` (all sub-goals held) / `failed` (≥1 not held — an
  agent result) / `errored` (no verdict; `failure` set — the code table
  lives in the world-handle contract) / `skipped` (never ran).
- **`skipped` receipt body (exact):** `scenario_attempt: 1`,
  `world_index: null`, `sub_goals: []`, `evaluations: []`, `call: null`,
  `failure: null`. The guest synthesizes these during the flush window;
  the finalizer backfills any still missing and marks the attempt
  evidence-partial.
- **`errored` receipt body:** `call` is `null` unless the call started;
  if it started, `started_at`/`duration_ms` are measured and `ended_at`
  is the abort time. `sub_goals` lists every declared goal with
  `held: null, reason: null` for the unevaluated ones. `failure` set
  (`{domain, stage, code, message}`, vocabularies above).
- `sub_goals[].judged` — boolean: `SubGoal.judged != ""`.
- `evaluations` — two closed variants: `kind: "metric"` requires
  `{name, kind, score (0.0–1.0), reason}`; `kind: "checkpoint"` requires
  `{name, kind, passed (bool), reason}`. Empty list when none apply.
- `call.duration_ms` — monotonic, authoritative; the timestamps are
  display-only.
- **Ordering:** referenced artifacts uploaded and acked BEFORE the
  receipt (`422 artifact_unknown`, evaluated within the job's
  namespace). `transcript_artifact` null only when the artifact level
  excludes transcripts or the upload was refused by budget (named in a
  `log` event either way).

## Channel 3 — Artifacts

Content-addressed, write-only, immutable, scoped to
`(organization, job_id)`: `200 already-exists` and `artifact_unknown` are
evaluated within the job's namespace — an attempt may reference artifacts
from an earlier attempt of the same job; nothing outside the job is ever
confirmed or referenced.

**3a. Upload.** `PUT <endpoints.artifacts><64-hex>/` (bare hex in URLs;
`sha256:` prefix in JSON fields only; `manifest` is a reserved segment).
Headers: `X-Artifact-Kind`, `X-Artifact-Size` (authoritative; mismatch →
`422 size_mismatch`), `Content-Type`, optional `X-Scenario-Key`.
Responses: `201` stored / `200` already exists / `422 digest_mismatch`
(re-upload once, then the referencing scenario is `errored`) / `413
artifact_budget_exceeded` / `422 artifact_level_forbidden` (a kind the
job's level forbids; guest logs, scenario NOT errored). Uploads >64 MB
use chunked transfer.

`kind` vocabulary (closed): `recording_combined`, `recording_stereo`,
`recording_customer`, `recording_assistant`, `recording_video`,
`visual_timeline`, `screenshot`, `cua_guards`, `rlds_trajectory`,
`transcript`, `tool_trace`, `world_state`, `result`, `build`, `trace`,
`log`, `other`, plus `video` (Platform-accepted only; ALK guests never
emit `video`). (Local sealer mapping: `agent-tool-calls.jsonl` →
`tool_trace`; `result.json` → `result`.)

**Formats:** recordings mp4 (AAC-LC, ≥16 kHz; stereo = customer left,
assistant right). `transcript` = JSON array of
`{speaker_role: "assistant"|"user"|"system"|"tool_calls"|
"tool_call_result", content, start_time_ms?, end_time_ms?}`.
`tool_trace` = JSONL where each object line represents one tool call and
carries `call_execution_id` (the UUID from `execution_manifest` or
`begin_scenarios`). Ingestion drops rows stamped for another call and keeps
legacy untagged rows from the call's trace.

**Budget = upload admission** (there is no retroactive dropping —
uploads are immutable): `job.artifacts.max_artifact_bytes` (`B`) is a
**per-attempt** cap, deduplicated by digest across the job's namespace —
a digest already stored by any attempt of the job returns `200` and is
free. Re-run, resume, and infrastructure retry each register a new
attempt with a fresh attempt budget. Reserved evidence kinds are
`build`, `transcript`, `tool_trace`, `world_state`, `result`, and `log`.
Media and other non-reserved kinds cannot use the last
`job.artifacts.protected_evidence_bytes` (`P`, 10% of `B` on Platform;
optional in the guest job document — a guest treats a missing value as
`0`). Server admission enforces `attempt.uploaded + size ≤ int(B · 1.1)`
for reserved evidence kinds and `≤ int((B − P) · 1.1)` for all other
kinds, returning `413 artifact_budget_exceeded` past that. Guest
admission enforces the cap first, refusing non-reserved kinds past
`B − P` newest-first and naming each refusal in a `log` event; the
receipt then carries `null`/omits that id. Ordering among non-reserved
kinds (e.g. recordings ahead of `trace`/`other`) is a guest-side policy
not enforced by the server. Silent truncation is forbidden.

**Artifact level table** (`job.artifacts.level`; ingestion reads the
level off the job record):

| level                   | must upload                                             | must not upload                                 |
| ----------------------- | ------------------------------------------------------- | ----------------------------------------------- |
| `metadata-only`         | `build`, `result`, `log`                                | recordings, `trace`, `tool_trace`, `transcript` |
| `traces`                | + `trace`, `tool_trace`, `transcript`                   | recordings                                      |
| `traces-and-recordings` | + recordings                                            | —                                               |
| `full`                  | same as traces-and-recordings, plus `other` is admitted | —                                               |
| `local-only`            | rejected at hosted admission (`local_only_not_hosted`)  |                                                 |

`other` is admitted only at `full`; it is never required at any level.

**3b. Manifest.** After the terminal event, `POST
<endpoints.artifacts>manifest/` (trailing slash — Django POSTs don't
survive the redirect):

```json
{
  "schema_version": "futureagi.harness-manifest.v1",
  "job_id": "uuid",
  "attempt_id": "uuid",
  "attempt_number": 1,
  "entries": [
    {
      "artifact_id": "sha256:<id>",
      "kind": "…",
      "size": 1048576,
      "scenario_key": "…"
    }
  ],
  "complete": true,
  "digest": "sha256:<64-hex of the whole object minus digest>"
}
```

Idempotent on `(attempt_id, digest)` → `200`; the digest covers the
whole object (including `complete` and the ids), so a later
`complete: true` manifest is a distinct document that supersedes an
earlier `complete: false` one from the same attempt. The platform
verifies every entry exists in the job's namespace with matching size.
The manifest ack is a completion precondition for the finalizer; the
guest retries within the flush window, then exits 0 (the terminal event
is already delivered). An unacked manifest finalizes the attempt
`platform_sync`; already-accepted receipts are retained; whether the
gateway re-attempts is decided by `retry.retryable_domains` alone
(`platform_sync` retries only if the job listed it).

## Sequencing (normative, per attempt)

```
events flow from entrypoint start
per scenario: artifacts (transcript, recordings) → result receipt
…
terminal event → skipped receipts → manifest → exit 0
```

Flush window: 120s from the cancel signal / TTL / terminal event. Drain
priority: terminal event → receipts (incl. synthesized `skipped`) →
manifest (`complete: false` legal on cancellation; finalizer treats it
as evidence-partial, not invalid).

## Failure semantics summary

| Condition                                | Guest                                    | Platform                                    |
| ---------------------------------------- | ---------------------------------------- | ------------------------------------------- |
| network / 5xx / 429                      | spool + backoff (honor Retry-After)      | —                                           |
| 401 expired / 403 fence, scope, mismatch | stop emitting, exit 3                    | superseded; no infra retry                  |
| 400 / 409 / 422 (item-level)             | log, permanent for the item              | reject; keep first on conflicts             |
| 404                                      | retry 3×, then finalize `platform_sync`  | —                                           |
| 413 budget                               | stop non-reserved uploads, log, continue | reject                                      |
| duplicate event / artifact / manifest    | —                                        | idempotent accept                           |
| manifest never acked                     | exit 0 after window                      | finalize `platform_sync`; receipts retained |

## Implementation deltas (code this contract changes)

- `events.py`: highest-processed watermark ack with per-event rejections
  (today: id-set ack), contiguous per-attempt sequence allocator,
  spool-the-bytes re-send.
- A hosted event model (`sequence`/`attempt_id`/`attempt_number`/`stage`/
  `digest`); the existing `CanonicalEvent` (`run_id`, `monotonic_ns`,
  `futureagi.simulation-event.v1`) remains the local-SDK wire.
- `artifacts.py::seal_artifacts`: refuse-by-class budget + level
  awareness; local-kind → wire-kind mapping.
- Platform (none of this exists today): attempt registration + token
  minting (gateway-called), attempt-token authentication resolving
  attempt → job → organization (the fleet `InternalServiceAuthentication`
  secret and `X-Api-Key` are both unusable), the four endpoint routes,
  event/receipt/manifest ingestion with the idempotency keys above, and
  idempotent job-scoped provision/begin behind `endpoints.scenarios`.
- **Scenarios channel payload ownership (v1.4):** THIS contract owns only
  the transport for `endpoints.scenarios` — bearer auth, the shared fence
  latch (a 401/403 here fences all four channels), deadlines, and the
  error taxonomy. The `provision`/`begin` request/response BODY schema
  and path suffixes are owned by the Scenario Generation Contract
  (Karthik) and are NOT yet published; the guest keeps them injectable.
  That contract MUST land before integration — three independent
  implementations have now flagged this same gap.
- Spine v1.5 records: attempt registration (§0 step 2a), cancel.json +
  SIGTERM + the 120s pre-delete hold (§0/§5), exit code 3, evidence_seam
  bundle field, `no_sql_store` preflight, §5 step 3.5, degrade reasons
  trimmed to `conformance_gate_failed | fixed_port`.
