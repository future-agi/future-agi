import { z } from "zod";

// Dedicated closed schema for GET /api/host-update-status/ so production
// builds validate responses without loading the multi-MB OpenAPI contract.
const UTC_TIMESTAMP_RE =
  /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/;
const RELEASE_VERSION_RE =
  /^v(0|[1-9][0-9]{0,17})\.(0|[1-9][0-9]{0,17})\.(0|[1-9][0-9]{0,17})(-(beta|rc)\.(0|[1-9][0-9]{0,17}))?$/;
const SLOT_ID_RE = /^[0-9a-f]{32}$/;
const CLOCK_RE = /^([01][0-9]|2[0-3]):[0-5][0-9]$/;

export const HOST_UPDATE_ENUMS = {
  availability: ["available", "unavailable", "unsupported"],
  resultReasonCode: [
    "not_configured",
    "not_reported",
    "unreadable",
    "malformed",
    "unsupported_schema",
    "untrusted_file",
    "clock_skew",
    "installation_mismatch",
  ],
  freshness: ["fresh", "stale", "unknown"],
  topology: ["standalone", "distributed"],
  runtimeState: ["consistent", "mixed", "unknown"],
  component: [
    "standalone",
    "backend",
    "frontend",
    "fi_collector",
    "agentcc_gateway",
    "serving",
    "serving_gpu",
    "code_executor",
    "simulation_runner",
  ],
  observation: ["known", "unknown", "not_deployed"],
  channel: ["stable", "beta"],
  versionPolicy: ["patch", "minor", "major"],
  automationMode: ["manual", "notify", "download", "apply"],
  automationState: [
    "not_implemented",
    "disabled",
    "manual",
    "enabled",
    "paused",
    "blocked",
  ],
  discoveryState: ["not_checked", "current", "available", "blocked", "failed"],
  verification: ["not_checked", "verified", "rejected"],
  reasonCode: [
    "manifest_unavailable",
    "signature_rejected",
    "channel_mismatch",
    "version_policy_blocked",
    "release_incomplete",
    "discovery_incomplete",
    "immutable_release_changed",
    "network_unavailable",
    "rate_limited",
    "cache_invalid",
    "ownership_unconfirmed",
    "deployment_files_mismatch",
    "required_env_missing",
    "unsupported_contract",
    "uncertified_release",
    "configuration_changed",
    "backup_required",
    "backup_failed",
    "backup_proof_invalid",
    "backup_expired",
    "stale_stage",
    "env_conflict",
    "initialization_required",
    "manual_stage_present",
    "recovery_required",
    "readiness_failed",
    "operation_interrupted",
    "operation_timeout",
    "rollback_ineligible",
    "rollback_failed",
    "failed_target_latched",
    "running_versions_unknown",
    "mixed_running_versions",
    "outside_window",
    "insufficient_window",
    "clock_skew",
    "timezone_unavailable",
    "host_verifier_required",
    "image_digest_mismatch",
    "disk_space_insufficient",
    "status_reporting_unavailable",
    "scheduler_unregistered",
    "unsupported_installation",
    "control_invalid",
    "process_failed",
    "restore_not_certified",
    "transition_not_rehearsed",
    "platform_not_rehearsed",
    "restore_procedure_unsupported",
    "migration_inventory_unsupported",
    "migration_inventory_mismatch",
    "backup_inventory_mismatch",
    "restore_capacity_unknown",
    "restore_capacity_insufficient",
    "restore_child_ambiguous",
    "restore_verification_failed",
    "automatic_recovery_pending",
    "restored_after_update_failure",
    "migration_exceeds_window",
    "insufficient_disk_for_migration",
    "backup_exceeds_window",
    "insufficient_disk_for_backup",
    "migration_stalled",
    "disk_watermark_abort",
  ],
  downloadState: [
    "not_downloaded",
    "downloading",
    "downloaded",
    "failed",
    "unknown",
  ],
  operationState: [
    "idle",
    "checking",
    "downloading",
    "backing_up",
    "staged",
    "awaiting_initialization",
    "applying",
    "verifying",
    "succeeded",
    "failed",
    "interrupted",
    "rolling_back",
    "rolled_back",
    "blocked",
    "unknown",
    "restoring",
    "restored",
    "recovery_required",
  ],
  operationKind: ["check", "download", "apply", "rollback", "restore"],
  operationStage: [
    "planning",
    "backup",
    "image_fetch",
    "image_verification",
    "env_selection",
    "production_initialization",
    "rollout",
    "readiness",
    "recovery",
    "quiescence",
    "restore",
    "stability",
  ],
  operationPhase: [
    "attempt_reserved",
    "quiescing",
    "quiesced",
    "archiving",
    "backup_sealed",
    "env_commit_pending",
    "env_selected",
    "target_create_pending",
    "target_created",
    "target_starting",
    "target_verifying",
    "success_decided",
    "success_metadata_committed",
    "succeeded",
    "restore_decided",
    "restore_quiescing",
    "restore_quiesced",
    "restore_inputs_verified",
    "restoring_volumes",
    "restore_files_verified",
    "config_revert_pending",
    "config_reverted",
    "restore_data_committed",
    "previous_create_pending",
    "previous_created",
    "previous_start_armed",
    "previous_starting",
    "previous_verifying",
    "restore_verified",
    "restore_metadata_committed",
    "restored",
    "abort_quiescence",
    "failed_available",
  ],
  lastRunKind: ["apply", "rollback"],
  lastRunOutcome: [
    "succeeded",
    "staged",
    "rolled_back",
    "failed_before_rollout",
    "failed_during_rollout",
    "interrupted_before_rollout",
    "interrupted_during_rollout",
    "blocked",
  ],
  fallbackOutcome: ["none", "succeeded", "failed", "ineligible"],
  forwardResult: [
    "not_started",
    "running",
    "succeeded",
    "failed",
    "interrupted",
  ],
  restoreState: [
    "not_needed",
    "running",
    "verified",
    "failed",
    "recovery_required",
  ],
  backupState: [
    "not_evaluated",
    "required",
    "reported_complete",
    "failed",
    "explicitly_skipped",
    "pending",
    "quiescing",
    "sealed",
  ],
  readiness: ["unknown", "pending", "passed", "failed"],
  automaticRollback: ["unsupported", "disabled", "eligible", "ineligible"],
  operatorAction: [
    "none",
    "inspect_host",
    "prepare_installation",
    "initialize_then_apply",
    "review_recovery",
    "repair_status_reporting",
  ],
  fallbackStrategy: ["restore_backup", "none"],
  lossWindowQualification: [
    "not_applicable",
    "bounded",
    "conservative",
    "unknown",
  ],
  guidanceId: ["none", "inspect_host", "review_recovery"],
};

const nonNegativeSafeInt = z.number().int().min(0).max(Number.MAX_SAFE_INTEGER);

const utcTimestamp = z
  .string()
  .length(20)
  .regex(UTC_TIMESTAMP_RE)
  .refine((value) => {
    const time = new Date(value);
    return (
      Number.isFinite(time.getTime()) &&
      time.toISOString() === value.replace("Z", ".000Z")
    );
  });

const releaseVersion = z.string().min(1).max(128).regex(RELEASE_VERSION_RE);
const slotId = z.string().min(1).max(32).regex(SLOT_ID_RE);

const uniqueArray = (itemSchema, min, max) =>
  z
    .array(itemSchema)
    .min(min)
    .max(max)
    .refine((items) => new Set(items).size === items.length);

const timezone = z
  .string()
  .min(1)
  .max(64)
  .refine((value) => {
    try {
      new Intl.DateTimeFormat("en", { timeZone: value });
      return true;
    } catch {
      return false;
    }
  });

const clock = z.string().min(1).max(5).regex(CLOCK_RE);

const maintenanceWindowSchema = z
  .discriminatedUnion("kind", [
    z.object({ kind: z.literal("always"), timezone }).strict(),
    z
      .object({
        kind: z.literal("interval"),
        timezone,
        days_of_week: uniqueArray(z.number().int().min(1).max(7), 1, 7),
        start: clock,
        end: clock,
      })
      .strict(),
  ])
  .nullable();

const freshnessSchema = z.enum(HOST_UPDATE_ENUMS.freshness);
const componentNameSchema = z.enum(HOST_UPDATE_ENUMS.component);
const reasonCodeList = uniqueArray(z.enum(HOST_UPDATE_ENUMS.reasonCode), 0, 12);
const restoreStateSchema = z.enum(HOST_UPDATE_ENUMS.restoreState);

const installationSchema = z
  .object({
    slot_id: slotId,
    topology: z.enum(HOST_UPDATE_ENUMS.topology),
    production: z.boolean(),
  })
  .strict();

const componentVersionSchema = z
  .object({
    component: componentNameSchema,
    selected_version: releaseVersion.nullable(),
    observed_versions: uniqueArray(releaseVersion, 0, 8),
    observation: z.enum(HOST_UPDATE_ENUMS.observation),
  })
  .strict();

const versionsSchema = z
  .object({
    observed_at: utcTimestamp.nullable(),
    runtime_state: z.enum(HOST_UPDATE_ENUMS.runtimeState),
    selected_release: releaseVersion.nullable(),
    running_release: releaseVersion.nullable(),
    components: z.array(componentVersionSchema).min(0).max(9),
  })
  .strict();

const policySchema = z
  .object({
    channel: z.enum(HOST_UPDATE_ENUMS.channel),
    version_policy: z.enum(HOST_UPDATE_ENUMS.versionPolicy),
    check_interval_seconds: z.number().int().min(300).max(86400),
  })
  .strict();

const automationSchema = z
  .object({
    mode: z.enum(HOST_UPDATE_ENUMS.automationMode),
    enabled: z.boolean(),
    state: z.enum(HOST_UPDATE_ENUMS.automationState),
    paused_until: utcTimestamp.nullable(),
    pause_indefinite: z.boolean(),
    maintenance_window: maintenanceWindowSchema,
    last_tick_at: utcTimestamp.nullable(),
    next_check_at: utcTimestamp.nullable(),
    next_action_at: utcTimestamp.nullable(),
  })
  .strict();

const discoverySchema = z
  .object({
    state: z.enum(HOST_UPDATE_ENUMS.discoveryState),
    last_attempt_at: utcTimestamp.nullable(),
    checked_at: utcTimestamp.nullable(),
    candidate_version: releaseVersion.nullable(),
    verification: z.enum(HOST_UPDATE_ENUMS.verification),
    reason_codes: reasonCodeList,
  })
  .strict();

const downloadSchema = z
  .object({
    state: z.enum(HOST_UPDATE_ENUMS.downloadState),
    target_version: releaseVersion.nullable(),
    completed_at: utcTimestamp.nullable(),
    verified_components: uniqueArray(componentNameSchema, 0, 9),
    reason_codes: reasonCodeList,
  })
  .strict();

const legacyOperationFields = {
  state: z.enum(HOST_UPDATE_ENUMS.operationState),
  kind: z.enum(HOST_UPDATE_ENUMS.operationKind).nullable(),
  stage: z.enum(HOST_UPDATE_ENUMS.operationStage).nullable(),
  started_at: utcTimestamp.nullable(),
  finished_at: utcTimestamp.nullable(),
  reported_at: utcTimestamp.nullable(),
  reason_codes: reasonCodeList,
};

const operationSchema = z.union([
  z.object(legacyOperationFields).strict(),
  z
    .object({
      ...legacyOperationFields,
      phase: z.enum(HOST_UPDATE_ENUMS.operationPhase).nullable(),
    })
    .strict(),
]);

const legacyLastRunFields = {
  kind: z.enum(HOST_UPDATE_ENUMS.lastRunKind),
  automatic: z.boolean(),
  outcome: z.enum(HOST_UPDATE_ENUMS.lastRunOutcome),
  from_version: releaseVersion.nullable(),
  target_version: releaseVersion.nullable(),
  finished_at: utcTimestamp.nullable(),
  fallback_outcome: z.enum(HOST_UPDATE_ENUMS.fallbackOutcome),
};

const lastRunSchema = z
  .union([
    z.object(legacyLastRunFields).strict(),
    z
      .object({
        ...legacyLastRunFields,
        forward_result: z.enum(HOST_UPDATE_ENUMS.forwardResult),
        restore_result: restoreStateSchema,
        effective_version: releaseVersion.nullable(),
        failed_target_version: releaseVersion.nullable(),
      })
      .strict(),
  ])
  .nullable();

const safetyEstimatesSchema = z
  .object({
    backup_seconds: nonNegativeSafeInt,
    migration_seconds: nonNegativeSafeInt,
    restore_seconds: nonNegativeSafeInt,
    extra_disk_bytes: nonNegativeSafeInt,
    backup_required_free_bytes: nonNegativeSafeInt,
    docker_required_free_bytes: nonNegativeSafeInt,
    protected_restore_reserve_bytes: nonNegativeSafeInt,
    forward_seconds: nonNegativeSafeInt,
    recovery_seconds: nonNegativeSafeInt,
    total_seconds: nonNegativeSafeInt,
    migration_deadline_seconds: nonNegativeSafeInt,
    migration_stall_timeout_seconds: nonNegativeSafeInt,
  })
  .strict();

const legacySafetyFields = {
  backup_required: z.boolean(),
  backup_state: z.enum(HOST_UPDATE_ENUMS.backupState),
  readiness: z.enum(HOST_UPDATE_ENUMS.readiness),
  automatic_rollback: z.enum(HOST_UPDATE_ENUMS.automaticRollback),
  operator_action: z.enum(HOST_UPDATE_ENUMS.operatorAction),
};

const safetySchema = z.union([
  z.object(legacySafetyFields).strict(),
  z
    .object({
      ...legacySafetyFields,
      fallback_strategy: z.enum(HOST_UPDATE_ENUMS.fallbackStrategy),
      restore_state: restoreStateSchema,
      snapshot_at: utcTimestamp.nullable(),
      loss_window_start: utcTimestamp.nullable(),
      loss_window_end: utcTimestamp.nullable(),
      loss_window_qualification: z.enum(
        HOST_UPDATE_ENUMS.lossWindowQualification,
      ),
      guidance_id: z.enum(HOST_UPDATE_ENUMS.guidanceId),
      estimates: safetyEstimatesSchema.nullable(),
      failed_target_version: releaseVersion.nullable(),
    })
    .strict(),
]);

const snapshotSchema = z
  .object({
    schema_version: z.literal(1),
    sequence: nonNegativeSafeInt,
    generated_at: utcTimestamp,
    installation: installationSchema,
    versions: versionsSchema,
    policy: policySchema,
    automation: automationSchema,
    discovery: discoverySchema,
    download: downloadSchema,
    operation: operationSchema,
    last_run: lastRunSchema,
    safety: safetySchema,
  })
  .strict();

const resultSchema = z
  .object({
    api_schema_version: z.literal(1),
    availability: z.enum(HOST_UPDATE_ENUMS.availability),
    reason_code: z.enum(HOST_UPDATE_ENUMS.resultReasonCode).nullable(),
    freshness: freshnessSchema,
    age_seconds: nonNegativeSafeInt.nullable(),
    discovery_freshness: freshnessSchema,
    versions_freshness: freshnessSchema,
    progress_freshness: freshnessSchema,
    snapshot: snapshotSchema.nullable(),
  })
  .strict();

export const hostUpdateStatusResponseSchema = z
  .object({
    status: z.literal(true),
    result: resultSchema,
  })
  .strict();
