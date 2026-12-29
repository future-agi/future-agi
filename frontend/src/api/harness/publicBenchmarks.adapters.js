// Canonical API adapters for Public Benchmarks (T26).
// Kept pure & dependency-free so every API module can import them without cycles.

const splitsFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  const hasNumericCount =
    Number.isFinite(raw.train) ||
    Number.isFinite(raw.test) ||
    Number.isFinite(raw.validation);
  if (!hasNumericCount) return null;
  const normalized = {
    train: Number.isFinite(raw.train) ? raw.train : 0,
    test: Number.isFinite(raw.test) ? raw.test : 0,
  };
  if (Number.isFinite(raw.validation)) {
    normalized.validation = raw.validation;
  }
  return normalized;
};

export const nonDeterministicPinningFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  return {
    judgeModelId: raw.judge_model_id || null,
    temperature: raw.temperature ?? null,
    seed: raw.seed ?? null,
    judgePromptDigest: raw.judge_prompt_digest || null,
    repeats: raw.repeats ?? null,
  };
};

export const parityFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  return {
    matched: raw.matched ?? 0,
    total: raw.total ?? 0,
    isMatched: Boolean(raw.is_matched),
    knownFailures: raw.known_failures ?? 0,
    knownFailureTask: raw.known_failure_task || null,
    knownFailureMatched: Boolean(raw.known_failure_matched),
    referenceAgent: raw.reference_agent || null,
    verificationMode: raw.verification_mode || null,
    sourceMode: raw.source_mode || null,
    worldRuntime: raw.world_runtime || null,
    fixtureDigest: raw.fixture_digest || null,
    rows: (Array.isArray(raw.rows) ? raw.rows : []).map((row) => ({
      task: row.task,
      upstream: row.upstream,
      hosted: row.hosted,
      match: Boolean(row.match),
      knownFailure: Boolean(row.known_failure),
    })),
    mismatch: raw.mismatch
      ? {
          task: raw.mismatch.task,
          why: raw.mismatch.why,
          fixAction: raw.mismatch.fix_action,
          fixLabel: raw.mismatch.fix_label,
          configKey: raw.mismatch.config_key,
          currentValue: raw.mismatch.current_value,
          upstreamValue: raw.mismatch.upstream_value,
        }
      : null,
  };
};

export const benchmarkCatalogEntryFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  return {
    id: raw.id,
    name: raw.name,
    category: raw.category || null,
    runnerKind: raw.runner_kind || null,
    family: raw.family || null,
    domain: raw.domain || null,
    modality: raw.modality || null,
    agentType: raw.agent_type || null,
    description: raw.description || raw.summary || "",
    summary: raw.summary || raw.description || "",
    upstream: raw.upstream || null,
    upstreamUrl: raw.upstream_url || null,
    license: raw.license || null,
    sourceMode: raw.source_mode || null,
    worldRuntime: raw.world_runtime || null,
    defaultRevision: raw.default_revision || null,
    latestRevision: raw.latest_revision || null,
    availableRevisions: (Array.isArray(raw.available_revisions)
      ? raw.available_revisions
      : []
    ).map((rev) => ({
      revision: rev.revision,
      label: rev.label || rev.revision,
      releasePrefix: rev.release_prefix || null,
      releasedAt: rev.released_at || null,
    })),
    graderKind: raw.grader_kind || null,
    graderLabel: raw.grader_label || null,
    metricName: raw.metric_name || null,
    defaultRepeats: raw.default_repeats ?? null,
    upstreamTotalTasks: raw.upstream_total_tasks ?? 0,
    defaultSplits: splitsFromApi(raw.default_splits),
    testOnly: Boolean(raw.test_only),
    rlAllowed: Boolean(raw.rl_allowed),
    rlMessage: raw.rl_message || null,
    accessStatus: raw.access_status || "available",
    accessLabel: raw.access_label || null,
    accessNote: raw.access_note || null,
    licenseSpdx: raw.license_spdx || null,
    licenseLabel: raw.license_label || null,
    commercialUse:
      typeof raw.commercial_use === "boolean" ? raw.commercial_use : null,
    backedTaskCount:
      typeof raw.backed_task_count === "number" ? raw.backed_task_count : null,
    evaluationOnly:
      typeof raw.evaluation_only === "boolean"
        ? raw.evaluation_only
        : Boolean(raw.test_only),
    module: raw.module || null,
    attribution: raw.attribution || null,
    defaultRuntimeConfig: raw.default_runtime_config || null,
    upstreamRuntimeConfig: raw.upstream_runtime_config || null,
    knownFailureTask: raw.known_failure_task || null,
    sampleTasks: Array.isArray(raw.sample_tasks) ? raw.sample_tasks : [],
    subsetPresets: (Array.isArray(raw.subset_presets)
      ? raw.subset_presets
      : []
    ).map((preset) => ({
      id: preset.id,
      label: preset.label,
      size: preset.size,
      splits: splitsFromApi(preset.splits),
    })),
    determinism: raw.determinism || null,
    deterministicChecks: Array.isArray(raw.deterministic_checks)
      ? raw.deterministic_checks
      : [],
    llmJudgedChecks: Array.isArray(raw.llm_judged_checks)
      ? raw.llm_judged_checks
      : [],
    determinismNote: raw.determinism_note || null,
    nonDeterministicPinning: nonDeterministicPinningFromApi(
      raw.non_deterministic_pinning,
    ),
  };
};

export const benchmarkImportFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  return {
    id: raw.id,
    benchmarkId: raw.benchmark_id || null,
    benchmarkName: raw.benchmark_name || null,
    category: raw.category || null,
    runnerKind: raw.runner_kind || null,
    upstream: raw.upstream || null,
    upstreamUrl: raw.upstream_url || null,
    upstreamRevision: raw.upstream_revision || null,
    license: raw.license || null,
    sourceMode: raw.source_mode || null,
    worldRuntime: raw.world_runtime || null,
    graderKind: raw.grader_kind || null,
    graderLabel: raw.grader_label || null,
    metricName: raw.metric_name || null,
    repeats: raw.repeats ?? null,
    status: raw.status || null,
    releaseId: raw.release_id || null,
    name: raw.name || null,
    taskSelectionMode: raw.task_selection_mode || "all",
    isSubset: Boolean(raw.is_subset),
    subsetLabel: raw.subset_label || null,
    selectedTaskIds: Array.isArray(raw.selected_task_ids)
      ? raw.selected_task_ids
      : [],
    selectedTaskCount: raw.selected_task_count ?? 0,
    upstreamTotalTasks: raw.upstream_total_tasks ?? 0,
    splits: splitsFromApi(raw.splits),
    testOnly: Boolean(raw.test_only),
    rlAllowed: Boolean(raw.rl_allowed),
    rlMessage: raw.rl_message || null,
    runtimeConfig: raw.runtime_config || null,
    // Optional: tasks the import couldn't adapt and graders it swapped in.
    // Shown in the "About this import" panel when the API sends them.
    unadaptedTasks: Array.isArray(raw.unadapted_tasks)
      ? raw.unadapted_tasks.map((item) =>
          typeof item === "string"
            ? { task: item, reason: null }
            : { task: item?.task || null, reason: item?.reason || null },
        )
      : [],
    graderSubstitutions: Array.isArray(raw.grader_substitutions)
      ? raw.grader_substitutions.map((item) => ({
          original: item?.original || null,
          used: item?.used || null,
          reason: item?.reason || null,
        }))
      : [],
    parityMatched: Boolean(raw.parity_matched),
    determinism: raw.determinism || null,
    deterministicChecks: Array.isArray(raw.deterministic_checks)
      ? raw.deterministic_checks
      : [],
    llmJudgedChecks: Array.isArray(raw.llm_judged_checks)
      ? raw.llm_judged_checks
      : [],
    determinismNote: raw.determinism_note || null,
    nonDeterministicPinning: nonDeterministicPinningFromApi(
      raw.non_deterministic_pinning,
    ),
    parity: parityFromApi(raw.parity),
    lockedRelease: raw.locked_release || null,
    environmentId: raw.environment_id || null,
    supersedesEnvironmentId: raw.supersedes_environment_id || null,
    parityJobId: raw.parity_job_id || null,
    parityJobStatus: raw.parity_job_status || null,
    lockJobId: raw.lock_job_id || null,
    lockJobStatus: raw.lock_job_status || null,
    jobFailure: raw.job_failure
      ? {
          code: raw.job_failure.code || null,
          message: raw.job_failure.message || null,
          stage: raw.job_failure.stage || null,
        }
      : null,
  };
};

export const ACTIVE_BENCHMARK_JOB_STATUSES = new Set([
  "received",
  "queued",
  "waiting_for_capacity",
  "admitted",
  "provisioning",
  "running",
  "finalizing",
  "cleaning_up",
  "retry_wait",
]);

export const isBenchmarkParityRunning = (detail) =>
  detail?.status === "checking_parity" ||
  ACTIVE_BENCHMARK_JOB_STATUSES.has(detail?.parityJobStatus);

export const isBenchmarkLockRunning = (detail) =>
  detail?.status === "locking" ||
  ACTIVE_BENCHMARK_JOB_STATUSES.has(detail?.lockJobStatus);

export const benchmarkReleaseFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  return {
    isLocked: Boolean(raw.is_locked),
    source: raw.source || null,
    sourceMode: raw.source_mode || null,
    worldRuntime: raw.world_runtime || null,
    category: raw.category || null,
    runnerKind: raw.runner_kind || null,
    benchmarkId: raw.benchmark_id || null,
    benchmarkName: raw.benchmark_name || null,
    releaseId: raw.release_id || null,
    environmentReleaseId: raw.environment_release_id || null,
    environmentReleaseDigest: raw.environment_release_digest || null,
    suiteReleaseId: raw.suite_release_id || null,
    suiteReleaseDigest: raw.suite_release_digest || null,
    upstream: raw.upstream || null,
    upstreamUrl: raw.upstream_url || null,
    upstreamRevision: raw.upstream_revision || null,
    graderKind: raw.grader_kind || null,
    graderLabel: raw.grader_label || null,
    determinism: raw.determinism || null,
    deterministicChecks: Array.isArray(raw.deterministic_checks)
      ? raw.deterministic_checks
      : [],
    llmJudgedChecks: Array.isArray(raw.llm_judged_checks)
      ? raw.llm_judged_checks
      : [],
    determinismNote: raw.determinism_note || null,
    nonDeterministicPinning: nonDeterministicPinningFromApi(
      raw.non_deterministic_pinning,
    ),
    metricName: raw.metric_name || null,
    repeats: raw.repeats ?? null,
    license: raw.license || null,
    licenseSpdx: raw.license_spdx || null,
    licenseLabel: raw.license_label || null,
    commercialUse:
      typeof raw.commercial_use === "boolean" ? raw.commercial_use : null,
    backedTaskCount:
      typeof raw.backed_task_count === "number" ? raw.backed_task_count : null,
    evaluationOnly:
      typeof raw.evaluation_only === "boolean"
        ? raw.evaluation_only
        : Boolean(raw.test_only),
    domain: raw.domain || null,
    module: raw.module || null,
    attribution: raw.attribution || null,
    isSubset: Boolean(raw.is_subset),
    subsetLabel: raw.subset_label || null,
    upstreamTotalTasks: raw.upstream_total_tasks ?? null,
    splits: splitsFromApi(raw.splits),
    testOnly: Boolean(raw.test_only),
    rlAllowed: Boolean(raw.rl_allowed),
    rlMessage: raw.rl_message || null,
    frozenSummary: raw.frozen_summary || null,
    parity: parityFromApi(raw.parity),
  };
};

export const upstreamUpdateFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  return {
    available: Boolean(raw.available),
    benchmarkId: raw.benchmark_id || null,
    currentRevision: raw.current_revision || null,
    upstreamRevision: raw.upstream_revision || null,
    releaseId: raw.release_id || null,
    notComparable: raw.not_comparable !== false,
    notComparableLabel: raw.not_comparable_label || "Not comparable",
    actionLabel: raw.action_label || "Import new release",
    summary: raw.summary || null,
  };
};

export const officialBenchmarkScoreFromApi = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  const hasScore = typeof raw.score === "number";
  return {
    benchmarkName: raw.benchmark_name || null,
    releaseId: raw.release_id || null,
    upstreamRevision: raw.upstream_revision || null,
    graderKind: raw.grader_kind || null,
    graderLabel: raw.grader_label || null,
    metricName: raw.metric_name || null,
    repeats: raw.repeats ?? null,
    score: hasScore ? raw.score : null,
    passed: raw.passed ?? null,
    total: raw.total ?? null,
    gradedTasks: raw.graded_tasks ?? null,
    excludedTasks: raw.excluded_tasks ?? null,
    erroredTrials: raw.errored_trials ?? null,
    ungradedTrials: raw.ungraded_trials ?? null,
    gradingStatus: raw.grading_status || (hasScore ? "graded" : "ungraded"),
    isSubset: Boolean(raw.is_subset),
    subsetLabel: raw.subset_label || null,
    note: raw.note || null,
  };
};
