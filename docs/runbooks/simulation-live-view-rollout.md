# Simulation Live View — Rollout, Observability, and Rollback Runbook

Operational guide for shipping, verifying, monitoring, and rolling back
**Simulation Live View** (`simulate.liveView`) across the Django/Channels
platform backend, Temporal runner workers, and the Agent Learning Kit (ALK)
hosted sandbox runtime.

> **Runbook status:** Grounded in the merged Simulation Live View implementation
> on `feat/live-view` (migrations `0170`..`0177`, `api_contracts/harness/live-view.md`,
> and `api_contracts/harness/outbound-channels.md` v1.4). Every migration filename,
> column/table name, Python helper, Redis cache prefix, close code, Temporal schedule,
> and structured log event in this runbook is verified against HEAD.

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
    [§5.1 Paths Not Gated by `simulate.liveView`](#paths-not-gated-by-simulateliveview-and-in-flight-v14-guests) for non-gated backend paths).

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
| **G5** | Merge `feat/live-view` -> `dev` -> `main` and phased flag rollout           | G4 green, zero open rechecks, runbook verified against HEAD | Release owner    |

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

- [ ] Additive Live View migrations (`0202`..`0208`) applied cleanly in **both US and EU production**:
      - `futureagi/simulate/migrations/0202_live_view_event_ingestion.py`:
        - `simulate_hosted_harness_attempt.last_guest_event_at` (`TIMESTAMPTZ NULL`)
        - `simulate_hosted_harness_event.live_seq` (`BIGINT NULL`, no `CHECK` constraint so `ADD COLUMN` is metadata-only)
        - `simulate_hosted_harness_job.live_event_seq` (`BIGINT NOT NULL DEFAULT 0`, no `CHECK` constraint)
      - `futureagi/simulate/migrations/0203_hosted_harness_event_live_indexes.py` (`idx_hevent_attempt_live_seq`, `idx_hevent_attempt_scen_lseq`, `idx_hevent_prunable_created`)
      - `futureagi/simulate/migrations/0204_call_execution_snapshot_customer_call_id.py` (`simulate_call_execution_snapshot.customer_call_id`)
      - `futureagi/simulate/migrations/0205_simulation_run_group.py` (`simulate_run_group`)
      - `futureagi/simulate/migrations/0206_hostedharnessjob_run_group_index.py` (`idx_hjob_run_group`)
      - `futureagi/simulate/migrations/0207_run_stop_record.py` (`simulate_run_stop_record`)
      - `futureagi/simulate/migrations/0208_simulation_run_share_link.py` (`simulate_run_share_link`)
      - **Concurrent index recovery (`0203`/`0206`):** `0203` creates three indexes in one `atomic = False` migration and Django records the migration only after all three complete. An interruption after the first or second index completes leaves already-finished `VALID` indexes (not only `INVALID` ones) that fail a rerun with `relation already exists`. Before rerunning `migrate` after any interrupted `0201` run, drop all three `0201` index names whether valid or invalid:
        `DROP INDEX CONCURRENTLY IF EXISTS "idx_hevent_attempt_live_seq";`
        `DROP INDEX CONCURRENTLY IF EXISTS "idx_hevent_attempt_scen_lseq";`
        `DROP INDEX CONCURRENTLY IF EXISTS "idx_hevent_prunable_created";`
        Similarly, after any interrupted `0206` run, drop its index whether valid or invalid before rerunning `migrate`:
        `DROP INDEX CONCURRENTLY IF EXISTS "idx_hjob_run_group";`
      - **Migration renumbering recovery (`0154`..`0161`, `0156`..`0163`, `0157`..`0164`, `0158`..`0165`, `0159`..`0166`, `0160`..`0167`, `0161`..`0168`, `0162`..`0169`, `0163`..`0170`, `0164`..`0171`, `0167`..`0174`, `0168`..`0175`, or `0169`..`0176` -> `0170`..`0177`, and `0170`..`0176` -> `0202`..`0208`, preview/staging/local DBs only):**
        **Final numbering:** the chain now follows `dev`'s simulate leaf `0201_backfill_simulateevalconfig_harness_managed` as `0202_live_view_event_ingestion`..`0208_simulation_run_share_link`. Apply the round mappings below, then rename `0170`..`0176` to `0202`..`0208` keeping each suffix (`0170_live_view_event_ingestion` -> `0202_live_view_event_ingestion` ... `0176_simulation_run_share_link` -> `0208_simulation_run_share_link`). The earlier eighth migration (`..._hosted_harness_attempt_uploaded_tool_traces`) was dropped because `dev` now scopes tool traces per attempt itself: on a database that applied it, delete its `django_migrations` row and drop the `simulate_hosted_harness_attempt.uploaded_tool_traces` column, after applying `dev`'s prerequisite migrations through `0201_backfill_simulateevalconfig_harness_managed`.
        No production database (US or EU) ever applied the earlier PR migration numbers. On any preview, local, or staging database that ran an earlier PR build — a round-1..3 build (`0154_live_view_event_ingestion`..`0161_hosted_harness_attempt_uploaded_tool_traces`), a round-4 build (`0156_live_view_event_ingestion`..`0163_hosted_harness_attempt_uploaded_tool_traces`), a round-5..6 build (`0157_live_view_event_ingestion`..`0164_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0157_merge_ready_locks_and_image_world_inspection`), a round-7 build (`0158_live_view_event_ingestion`..`0165_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0158_harness_catalogue_entries_and_interest`), a round-8 build (`0159_live_view_event_ingestion`..`0166_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0159_rl_evaluation`), a round-9 build (`0160_live_view_event_ingestion`..`0167_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0160_evidence_import_sources_and_reproduce`), a round-10 build (`0161_live_view_event_ingestion`..`0168_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0161_eval_result_replaced_verdict`), a round-11 build (`0162_live_view_event_ingestion`..`0169_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0162_alter_harnessagentversionruntime_source_kind`), a round-12 build (`0163_live_view_event_ingestion`..`0170_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0163_hostedharnessscenario_surface`), a round-13 build (`0164_live_view_event_ingestion`..`0171_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0164_harness_image_world_design_build`..`0166_harnessimageworldinspection_artifact_sources`), a round-14 build (`0167_live_view_event_ingestion`..`0174_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0167_agentfixrun_queue_admission_indexes`), a round-15 build (`0168_live_view_event_ingestion`..`0175_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0168_rl_certify_data`), or a round-16 build (`0169_live_view_event_ingestion`..`0176_hosted_harness_attempt_uploaded_tool_traces`, before `dev` merged `0169_alter_agentfixrun_state`) — Django will treat `0170`..`0177` as unapplied and fail with `already exists`. Always match `django_migrations` rows by **exact full migration `name`** (e.g. `WHERE app = 'simulate' AND name IN (...)`), **NEVER by numeric prefix**, so `dev`'s `0154_agent_version_skill`, `0155_agent_epoch_constraints`, `0156_harness_image_world_inspection`, `0157_merge_ready_locks_and_image_world_inspection`, `0158_harness_catalogue_entries_and_interest`, `0159_rl_evaluation`, `0160_evidence_import_sources_and_reproduce`, `0161_eval_result_replaced_verdict`, `0162_alter_harnessagentversionruntime_source_kind`, `0163_hostedharnessscenario_surface`, `0164_harness_image_world_design_build`, `0165_alter_harnessimageworldinspection_runtime`, `0166_harnessimageworldinspection_artifact_sources`, `0167_agentfixrun_queue_admission_indexes`, `0168_rl_certify_data`, and `0169_alter_agentfixrun_state` rows are never touched. Recover as follows:
        1. Check `SELECT name FROM django_migrations WHERE app = 'simulate' AND name >= '0154_' ORDER BY name;` and verify all Live View columns/tables/indexes are already present via [Query 2.1](#query-21-post-g2-schema-verification-us-and-eu-prod).
        2. Apply `dev`'s prerequisite migrations through `0169_alter_agentfixrun_state` first if not already present (`uv run python manage.py migrate simulate 0169_alter_agentfixrun_state`). Then, in one transaction matching **exact full `name` values only** (`WHERE app = 'simulate' AND name = ...` or `name IN (...)`), either rename the eight old Live View `django_migrations` rows to `0170`..`0177` using the applicable mapping below, or delete only those exact eight orphaned Live View rows and run `uv run python manage.py migrate simulate 0177_hosted_harness_attempt_uploaded_tool_traces --fake` after confirming the schema matches:
           - **Round-1..3 builds (`0154`..`0161` -> `0170`..`0177`):** `0154_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0155_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0156_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0157_simulation_run_group` -> `0173_simulation_run_group`, `0158_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0159_run_stop_record` -> `0175_run_stop_record`, `0160_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0161_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-4 builds (`0156`..`0163` -> `0170`..`0177`):** `0156_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0157_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0158_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0159_simulation_run_group` -> `0173_simulation_run_group`, `0160_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0161_run_stop_record` -> `0175_run_stop_record`, `0162_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0163_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-5..6 builds (`0157`..`0164` -> `0170`..`0177`):** `0157_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0158_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0159_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0160_simulation_run_group` -> `0173_simulation_run_group`, `0161_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0162_run_stop_record` -> `0175_run_stop_record`, `0163_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0164_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-7 builds (`0158`..`0165` -> `0170`..`0177`):** `0158_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0159_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0160_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0161_simulation_run_group` -> `0173_simulation_run_group`, `0162_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0163_run_stop_record` -> `0175_run_stop_record`, `0164_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0165_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-8 builds (`0159`..`0166` -> `0170`..`0177`):** `0159_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0160_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0161_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0162_simulation_run_group` -> `0173_simulation_run_group`, `0163_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0164_run_stop_record` -> `0175_run_stop_record`, `0165_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0166_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-9 builds (`0160`..`0167` -> `0170`..`0177`):** `0160_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0161_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0162_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0163_simulation_run_group` -> `0173_simulation_run_group`, `0164_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0165_run_stop_record` -> `0175_run_stop_record`, `0166_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0167_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-10 builds (`0161`..`0168` -> `0170`..`0177`):** `0161_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0162_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0163_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0164_simulation_run_group` -> `0173_simulation_run_group`, `0165_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0166_run_stop_record` -> `0175_run_stop_record`, `0167_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0168_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-11 builds (`0162`..`0169` -> `0170`..`0177`):** `0162_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0163_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0164_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0165_simulation_run_group` -> `0173_simulation_run_group`, `0166_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0167_run_stop_record` -> `0175_run_stop_record`, `0168_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0169_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-12 builds (`0163`..`0170` -> `0170`..`0177`):** `0163_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0164_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0165_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0166_simulation_run_group` -> `0173_simulation_run_group`, `0167_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0168_run_stop_record` -> `0175_run_stop_record`, `0169_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0170_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-13 builds (`0164`..`0171` -> `0170`..`0177`):** `0164_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0165_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0166_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0167_simulation_run_group` -> `0173_simulation_run_group`, `0168_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0169_run_stop_record` -> `0175_run_stop_record`, `0170_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0171_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-14 builds (`0167`..`0174` -> `0170`..`0177`):** `0167_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0168_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0169_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0170_simulation_run_group` -> `0173_simulation_run_group`, `0171_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0172_run_stop_record` -> `0175_run_stop_record`, `0173_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0174_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-15 builds (`0168`..`0175` -> `0170`..`0177`):** `0168_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0169_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0170_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0171_simulation_run_group` -> `0173_simulation_run_group`, `0172_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0173_run_stop_record` -> `0175_run_stop_record`, `0174_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0175_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
           - **Round-16 builds (`0169`..`0176` -> `0170`..`0177`):** `0169_live_view_event_ingestion` -> `0170_live_view_event_ingestion`, `0170_hosted_harness_event_live_indexes` -> `0171_hosted_harness_event_live_indexes`, `0171_call_execution_snapshot_customer_call_id` -> `0172_call_execution_snapshot_customer_call_id`, `0172_simulation_run_group` -> `0173_simulation_run_group`, `0173_hostedharnessjob_run_group_index` -> `0174_hostedharnessjob_run_group_index`, `0174_run_stop_record` -> `0175_run_stop_record`, `0175_simulation_run_share_link` -> `0176_simulation_run_share_link`, `0176_hosted_harness_attempt_uploaded_tool_traces` -> `0177_hosted_harness_attempt_uploaded_tool_traces`.
        3. Verify `uv run python manage.py showmigrations simulate` shows `0154_agent_version_skill`, `0155_agent_epoch_constraints`, `0156_harness_image_world_inspection`, `0157_merge_ready_locks_and_image_world_inspection`, `0158_harness_catalogue_entries_and_interest`, `0159_rl_evaluation`, `0160_evidence_import_sources_and_reproduce`, `0161_eval_result_replaced_verdict`, `0162_alter_harnessagentversionruntime_source_kind`, `0163_hostedharnessscenario_surface`, `0164_harness_image_world_design_build`, `0165_alter_harnessimageworldinspection_runtime`, `0166_harnessimageworldinspection_artifact_sources`, `0167_agentfixrun_queue_admission_indexes`, `0168_rl_certify_data`, `0169_alter_agentfixrun_state`, and `0170_live_view_event_ingestion` through `0177_hosted_harness_attempt_uploaded_tool_traces` all marked `[X]` with no orphaned old names remaining.
- [ ] Event ingestion allow-list (`_EVENT_TYPES` in
      `futureagi/simulate/services/hosted_harness_ingestion.py`) accepts all six
      v1.4 event types (`heartbeat`, `scenario_turn`, `scenario_grading`,
      `provider_paused`, `provider_resumed`, `call_monitor`) plus extended
      `call_connected` on `phone` and `livekit`.
- [ ] `call_monitor.listen_url` and LiveKit `room_name`/`livekit_url` are redacted to
      `{scenario_key, provider, expires_at, redacted: true}` before DB write and
      stored only in ephemeral Redis under `live_run:listen_url:<execution_id>:<scenario_key>`
      and `live_run:listen_livekit:<execution_id>:<scenario_key>` with TTL <= min(call length,
      `expires_at`, `job.deadline_at`, 3600 s) (`futureagi/simulate/services/live_listen_cache.py`).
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
      `queued`-run Temporal sweeper (`sweep-orphaned-queued-harness-runs`,
      activity `sweep_orphaned_queued_harness_runs`, every `60 s` on `default` queue)
      and live-view event retention pruner (`prune-old-live-view-events`,
      activity `prune_old_live_view_events`, daily `86400 s` on `default` queue,
      `LIVE_VIEW_EVENT_RETENTION_DAYS`, default `14`) are registered in
      `futureagi/tfc/temporal/schedules/simulate.py`.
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
- [ ] All migration names, cache prefixes, close codes, Temporal schedules, and
      structured log event names in Sections 1–5 match HEAD, and every alert rule
      has been tested in staging.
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

Run in **both US and EU production** before cutting G3. Verifies the guest-liveness
and per-run live sequence columns from `0202_live_view_event_ingestion.py` exist
(expect **3 rows**):

```sql
SELECT table_name, column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = 'public'
  AND (
    (table_name = 'simulate_hosted_harness_attempt' AND column_name = 'last_guest_event_at')
    OR (table_name = 'simulate_hosted_harness_event' AND column_name = 'live_seq')
    OR (table_name = 'simulate_hosted_harness_job' AND column_name = 'live_event_seq')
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

2. **Contiguous per-run `live_seq` check:** confirm accepted `log` events keep
   `live_seq IS NULL` while every accepted `LiveViewEventType` row receives a
   positive contiguous `live_seq` (expect **0 rows**):

```sql
SELECT event_id, attempt_id, event_type, live_seq, created_at
FROM simulate_hosted_harness_event
WHERE created_at >= NOW() - INTERVAL '30 minutes'
  AND accepted = TRUE
  AND (
    (event_type = 'log' AND live_seq IS NOT NULL)
    OR (
      event_type IN (
        'heartbeat',
        'scenario_started',
        'scenario_retried',
        'call_connected',
        'scenario_turn',
        'scenario_grading',
        'provider_paused',
        'provider_resumed',
        'call_monitor',
        'stage_changed',
        'terminal'
      )
      AND (live_seq IS NULL OR live_seq <= 0)
    )
  )
LIMIT 20;
```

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
  - **Public share links (`GET /simulate/v3/shared-runs/{token}/`):**
    `SharedRunReportView` (`futureagi/simulate/views/run_live.py`) fails closed
    with `404` (`code: "live_view_disabled"`) when neither
    `SIMULATE_LIVE_VIEW_ENABLED` nor `SIMULATE_LIVE_VIEW_ORG_IDS` is configured;
    otherwise it resolves the share link via `resolve_public_run_share_link(token)`
    and enforces `live_view_enabled(org=link.test_execution.run_test.organization)`,
    returning `404` (`code: "not_found"`) for disabled orgs, unknown tokens,
    expired tokens, and revoked tokens. Share links work for allowlisted orgs
    starting in Phase 1.
  - **WebSocket (`ws(s)://<PLATFORM_HOST>/ws/simulate/runs/{execution_id}/`):**
    authenticates via the `fi.auth.v1` / `bearer.<jwt>` subprotocol offer in
    `JWTAuthMiddleware` (with rolling-deploy `?token=<jwt>` fallback logged via
    `ws_query_token_auth`) and closes with **`1008`** (`LiveRunCloseCode.POLICY_VIOLATION`
    in `futureagi/sockets/consumers/live_run.py`) when `simulate.liveView` is
    disabled for the organization (`4401` unauthorized, `4403` forbidden, `1011`
    internal/transient error).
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
- [ ] **Public share link validation:** verify share link create,
      unauthenticated read (confirming response omits `listen_url`, LiveKit
      tokens, and mutation controls, and populates real trial durations), and
      revoke in Phase 1 for the allowlisted org.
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
  (`simulate_hosted_harness_attempt.last_guest_event_at`),
  and `cleanup_failed` jobs (`simulate_hosted_harness_job.cancel_confirmed_by`).

### 4.2 Recommended Grafana Dashboard (`Simulation Live View`)

| Panel                                   | Data source       | Signal / Metric                                                                                     | Healthy baseline                                     |
| --------------------------------------- | ----------------- | --------------------------------------------------------------------------------------------------- | ---------------------------------------------------- |
| Event ingest rate & rejections by type  | PostgreSQL / Loki | `simulate_hosted_harness_event` (`accepted`, `rejection_code`) + HTTP `POST .../events/`            | `0` `event_type_unknown`; `< 0.5%` schema rejections |
| Event ingest latency (p50 / p95 / p99)  | Mimir             | `POST /simulate/api/harness/attempts/{id}/events/`                                                  | `p95 < 200 ms`                                       |
| Live snapshot latency (p50 / p95 / p99) | Mimir             | `GET /simulate/v3/test-executions/{id}/live/`                                                       | `p95 < 300 ms`                                       |
| Snapshot & listen cache errors          | Loki              | `live_run_snapshot_cache_(read|write|delete)_failed` + `live listen (livekit )?cache .* failed`      | `0 / min`                                            |
| Active WebSocket connections            | Mimir / ingress   | Open connections on `/ws/simulate/runs/*`                                                            | Tracks active viewers smoothly                       |
| WebSocket connects & close codes        | Loki / ingress    | `live_run_ws_connected` / `live_run_ws_disconnected` (`close_code` `4401`/`4403`/`1008`/`1011`)      | Normal closes `1000`/`1001`; server errors `0`       |
| WebSocket publish & redaction safety    | Loki              | `live_run_ws_(publish|schedule)_failed`, `live_run_ws_channel_layer_missing`, `live_run_ws_sensitive_field_stripped` | `0 / min` (any redaction guard hit = page) |
| Stalled active runs (> 15 s guest gap)  | PostgreSQL        | `NOW() - last_guest_event_at > 15s` on active v1.4 attempts                                          | `0` sustained `> 60 s`                               |
| Provider 429/503 pauses by provider     | PostgreSQL        | `provider_paused` vs `provider_resumed` events + `provider_rate_limited` trials                      | Sporadic, clears within `Retry-After`                |
| Cleanup failures & 30-min cap alerts    | Loki / PostgreSQL | `simulate_hosted_harness_job.cancel_confirmed_by = 'cleanup_failed'` + `hosted_harness_cleanup_retry_exhausted` | `0`                                       |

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
`ws(s)://<PLATFORM_HOST>/ws/simulate/runs/{test_execution_id}/`
(authenticated via subprotocol `fi.auth.v1` / `bearer.<jwt>` with legacy
`?token=<jwt>` fallback; channel group `run-live-{test_execution_id}`;
unauthorized=`4401`, forbidden=`4403`, flag-off/policy=`1008`, internal error=`1011`).

- **Structured consumer & publish log events (`futureagi/sockets/consumers/live_run.py`
  and `futureagi/simulate/services/live_run_realtime.py`):**
  1. Connects/disconnects: `live_run_ws_connected`, `live_run_ws_disconnected`
     (`close_code` `4401`, `4403`, `1008`, `1011`). Also monitor ASGI/ingress
     non-`101` handshake rejections on `/ws/simulate/runs/` for pre-accept closes.
  2. Access-check & publish failures: `live_run_ws_connect_access_check_failed`,
     `live_run_ws_access_recheck_failed`, `live_run_ws_group_join_failed`,
     `live_run_ws_group_discard_failed`, `live_run_ws_publish_failed`,
     `live_run_ws_schedule_failed`, `live_run_ws_channel_layer_missing`.
  3. Defense-in-depth redaction guard: `live_run_ws_sensitive_field_stripped`
     (must always be `0` — page immediately).

```logql
sum by (close_code, region) (
  count_over_time(
    {service_name=~"futureagi-backend.*"}
      | json
      | event="live_run_ws_disconnected"
      | close_code=~"4401|4403|1008|1011" [5m]
  )
)
```

```logql
sum by (event, region) (
  count_over_time(
    {service_name=~"futureagi-backend.*"}
      | json
      | event=~"live_run_ws_(connect_access_check_failed|access_recheck_failed|group_join_failed|group_discard_failed|publish_failed|schedule_failed|channel_layer_missing|sensitive_field_stripped)" [5m]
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

**Loki (LogQL)** — Snapshot & listen-monitor Redis cache failures
(`futureagi/simulate/selectors/live_run.py` and
`futureagi/simulate/services/live_listen_cache.py`): spikes indicate Redis
degradation forcing DB fallback on `/live/` and failing closed on Vapi/LiveKit
Listen live.

```logql
sum by (event, region) (
  count_over_time(
    {service_name=~"futureagi-backend.*"}
      | json
      | event=~"live_run_snapshot_cache_(read|write|delete)_failed|live listen (livekit )?cache (read|write|delete|bulk delete) failed.*" [5m]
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

When a sandbox stop cannot confirm cleanup within `CLEANUP_GRACE`
(10 min in `futureagi/simulate/services/harness_cancel.py`),
`HostedHarnessJob.cancel_confirmed_by` and the active `simulate_run_stop_record`
row transition to `"cleanup_failed"`. `HostedHarnessGatewayWorkflow` bounds the
cleanup retry loop at `HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES = 30`
(`CLEANUP_RETRY_WINDOW` in `futureagi/simulate/services/harness_cancel.py`,
constant in `futureagi/simulate/temporal/constants.py`) and emits
`hosted_harness_cleanup_retry_exhausted` (`alert=True`) when exhausted.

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

**Loki (LogQL)** — 30-minute cleanup cap alert (page on any hit):

```logql
sum by (region) (
  count_over_time(
    {service_name=~".*temporal.*"}
      |= "hosted_harness_cleanup_retry_exhausted" [5m]
  )
)
```

**PostgreSQL** — Identify unverified sandboxes requiring manual teardown after a
`cleanup_failed` alert, including historical stops across resumes via
`simulate_run_stop_record`:

```sql
SELECT
  j.id AS job_id,
  j.test_execution_id,
  COALESCE(s.status, j.cancel_confirmed_by) AS stop_status,
  COALESCE(s.confirmed_by, j.cancel_confirmed_by) AS confirmed_by,
  COALESCE(s.requested_at, j.cancel_requested_at) AS requested_at,
  s.stop_number,
  a.id AS attempt_id,
  a.attempt_number,
  a.provider_ref AS sandbox_ref,
  a.cleanup_verified_at
FROM simulate_hosted_harness_job j
JOIN simulate_hosted_harness_attempt a
  ON a.job_id = j.id
LEFT JOIN simulate_run_stop_record s
  ON s.job_id = j.id
  AND s.deleted = FALSE
WHERE (j.cancel_confirmed_by = 'cleanup_failed' OR s.status = 'cleanup_failed')
  AND COALESCE(s.requested_at, j.cancel_requested_at) >= NOW() - INTERVAL '24 hours'
  AND a.cleanup_verified_at IS NULL
ORDER BY requested_at DESC;
```

### 4.4 Alerting Rules Summary

Thresholds marked _(initial)_ should be tuned after Phase 2 traffic baselines.

| Alert                           | Severity      | Condition                                                                                                                                      | Source                | First action                                                                                                                            |
| ------------------------------- | ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | --------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `LiveViewUnknownEventType`      | **Page**      | Any `rejection_code = 'event_type_unknown'` in 5 m                                                                                             | PostgreSQL / exporter | G2/G3 skew — check region backend SHA vs pinned ALK template; revert G3 pin (§5.2) if G2 is missing                                     |
| `LiveViewListenUrlLeakGuard`    | **Page**      | Query 2.3 > 0 OR `live_run_ws_sensitive_field_stripped` > 0                                                                                    | PostgreSQL / Loki     | Disable flag (§5.1), revert G3 pin (§5.2) or cancel affected Vapi runs, flush listen cache (§5.3), then flush again once runs drain     |
| `LiveViewCleanupRetryExhausted` | **Page**      | `hosted_harness_cleanup_retry_exhausted` > 0 in 5 m OR unverified `cleanup_failed` > 30 m                                                      | Loki / PostgreSQL     | Run Section 4.3F SQL to get `sandbox_ref`, verify/terminate sandbox manually in E2B/Daytona                                             |
| `LiveViewIngestLatencyHigh`     | **Warn/Page** | Ingest p95 > 200 ms for 5 m (warn) / > 500 ms for 5 m (page)                                                                                   | Mimir                 | Check PostgreSQL row lock contention on `simulate_hosted_harness_job` / `attempt` and Redis latency                                     |
| `LiveViewSnapshotLatencyHigh`   | **Warn/Page** | Snapshot p95 > 300 ms for 5 m (warn) / > 1000 ms for 5 m (page)                                                                                | Mimir                 | Check `live_run_snapshot_cache_(read|write|delete)_failed` logs and DB query plans on `simulate_hosted_harness_event`                   |
| `LiveViewSchemaRejectionsHigh`  | **Warn**      | `event_payload_invalid` > 1% of ingested events over 10 m _(initial)_                                                                          | PostgreSQL            | Inspect `rejection_message` sample; check for ALK contract drift                                                                        |
| `LiveViewWsAuthCloseSpike`      | **Warn**      | `live_run_ws_disconnected` with `close_code` in `4401`/`4403` > 20/min or > 5% of connects _(initial)_                                         | Loki / ingress        | Check JWT refresh, SAML guard, and workspace/org membership checks                                                                      |
| `LiveViewWsInternalErrors`      | **Page**      | `live_run_ws_disconnected` (`close_code=1011`) or `live_run_ws_(connect_access_check_failed|access_recheck_failed|group_join_failed)` > 5 / 5m | Loki                  | Check DB connectivity and Channels Redis health; UI falls back to 3 s snapshot polling                                                  |
| `LiveViewWsPublishFailures`     | **Warn**      | `live_run_ws_(publish_failed|schedule_failed|channel_layer_missing)` > 0 sustained 5 m                                                         | Loki                  | Inspect `CHANNEL_LAYERS` Redis; watch `/live/` polling load                                                                             |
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
   - All Live View migrations (`0170`..`0177`)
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
     closed with **`1008`** (`LiveRunCloseCode.POLICY_VIOLATION`).
   - Public share link `GET /simulate/v3/shared-runs/<TOKEN>/` returns HTTP `404`.

#### Paths Not Gated by `simulate.liveView` (and In-Flight v1.4 Guests)

`simulate.liveView` gates Live View read/management REST endpoints, WebSocket
subscriptions, public share reports, `RunDetail.jsx` live UI, live-view run
submit `202 run_submit_unconfirmed` handling (`futureagi/simulate/services/harness_provider.py`),
and inline blocker `PATCH` edits (`start_command` / `session_id` in
`futureagi/simulate/views/harness_environment.py`).

The following backend paths are **intentionally not gated** by `simulate.liveView`
and require §5.2 or §5.4 if they must be reverted:

1. **Guest v1.4 event ingestion** (`POST /simulate/api/harness/attempts/<attempt_id>/events/`
   in `futureagi/simulate/services/hosted_harness_ingestion.py`): sandboxes
   already running on a v1.4 ALK runtime continue posting `heartbeat`,
   `scenario_turn`, `scenario_grading`, `provider_paused`, `provider_resumed`,
   and `call_monitor` events, and the platform continues storing redacted rows
   and caching ephemeral Vapi/LiveKit listen entries (`live_run:listen_url:*`,
   `live_run:listen_livekit:*`) until each trial completes or is cancelled. To
   stop v1.4 emission for new runs, also execute **§5.2 (ALK template pin revert)**.
   For a listen-URL containment incident, revert the G3 pin and/or cancel
   affected runs, flush the listen caches (§5.3), and **flush again once runs
   drain** so in-flight guests cannot refill the cache.
2. **Hosted cancellation and deferred cleanup** (`_cancel_hosted_harness_job`
   in `futureagi/simulate/views/run_test.py`): routes hosted harness stops
   directly to the hosted gateway cancellation workflow, records
   `simulate_run_stop_record` history, and schedules deferred cleanup
   verification on signal failure independently of **both**
   `SIMULATE_LIVE_VIEW_ENABLED` and `TEMPORAL_TEST_EXECUTION_ENABLED`.
   Disabling `simulate.liveView` does not alter this cancellation route.
3. **Background Temporal maintenance schedules** (`futureagi/tfc/temporal/schedules/simulate.py`):
   `sweep-orphaned-queued-harness-runs` (60 s) and `prune-old-live-view-events`
   (daily, `LIVE_VIEW_EVENT_RETENTION_DAYS=14`) continue running independently
   of the UI flag.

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

Live View stores ephemeral snapshot read-model entries
(`futureagi/simulate/selectors/live_run.py`) and ephemeral Vapi/LiveKit listen
monitor entries (`futureagi/simulate/services/live_listen_cache.py`) in Django's
default Redis cache (`CACHES["default"]` in `futureagi/tfc/settings/settings.py`,
using `django_redis.cache.RedisCache` with `KEY_PREFIX="futureagi"`, version `1`,
producing Redis wire keys `futureagi:1:<django_cache_key>`).

| Purpose              | Django cache key prefix                | Redis wire key pattern (`django-redis`)                             | TTL                                                                                                                    |
| -------------------- | -------------------------------------- | ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| Snapshot cache       | `simulate:live-run:snapshot:v1:`       | `futureagi:1:simulate:live-run:snapshot:v1:<execution_id>:*`        | `30 s` active (`LIVE_RUN_SNAPSHOT_ACTIVE_TTL_SECONDS`), `300 s` terminal (`LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS`)    |
| Snapshot epoch       | `simulate:live-run:snapshot-epoch:v1:` | `futureagi:1:simulate:live-run:snapshot-epoch:v1:<execution_id>`    | `86400 s` (`LIVE_RUN_SNAPSHOT_EPOCH_TTL_SECONDS`)                                                                      |
| Vapi listen URL      | `live_run:listen_url:`                 | `futureagi:1:live_run:listen_url:<execution_id>:<scenario_key>`     | `<= 3600 s`, capped to call length, `expires_at`, and `job.deadline_at`                                                |
| LiveKit monitor room | `live_run:listen_livekit:`             | `futureagi:1:live_run:listen_livekit:<execution_id>:<scenario_key>` | `<= 3600 s`, capped to call length, `expires_at`, and `job.deadline_at` (viewer JWT max `300 s`)                       |

> **Safety rules:**
>
> - **NEVER run `FLUSHDB` or `FLUSHALL`:** Redis is shared with sessions, rate
>   limits, Celery, and Django Channels.
> - **NEVER run `KEYS` in production:** `KEYS` blocks the single-threaded Redis
>   event loop. Always use non-blocking `SCAN` + `UNLINK`.

**Option A — Invalidate snapshot and evict both Vapi and LiveKit listen keys for
a single run via Django management shell:**

```python
from simulate.models import HostedHarnessJob
from simulate.selectors.live_run import invalidate_live_run_snapshot
from simulate.services.live_listen_cache import clear_job_listen_urls

execution_id = "<EXECUTION_ID>"
invalidate_live_run_snapshot(execution_id)
job = HostedHarnessJob.no_workspace_objects.filter(
    test_execution_id=execution_id
).first()
if job is not None:
    clear_job_listen_urls(job)  # evicts both live_run:listen_url:* and live_run:listen_livekit:*
```

**Option B — Non-blocking Redis `SCAN` + `UNLINK` (all Live View keys or one
run):**

```sh
# Replace <REDIS_URL> with the region's REDIS_CACHE_URL (TLS/auth flags as required).
# Scope to a single run by replacing trailing '*' with '<EXECUTION_ID>*'.

for pattern in \
  'futureagi:1:simulate:live-run:snapshot:v1:*' \
  'futureagi:1:simulate:live-run:snapshot-epoch:v1:*' \
  'futureagi:1:live_run:listen_url:*' \
  'futureagi:1:live_run:listen_livekit:*'; do
  redis-cli -u "<REDIS_URL>" --scan --pattern "$pattern" \
    | xargs -r -n 100 redis-cli -u "<REDIS_URL>" UNLINK
done
```

Deleting snapshot keys is completely safe: the next `GET .../live/` rebuilds the
snapshot from PostgreSQL. Deleting cached listen-URL keys fails closed
(`listen.available = false`) without interrupting active voice calls.

### 5.4 Full Backend Release Rollback (Emergency Only)

Only required if a backend code defect affects paths not gated by
`simulate.liveView` (specifically guest v1.4 event ingestion, Temporal
hosted-cancel deferred cleanup in `futureagi/simulate/views/run_test.py`, or
background Temporal schedules listed in §5.1):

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
