// Pure copy & formatting helpers for Public Benchmarks (T26).
// Kept free of React components so helpers and UI stay cleanly separated.

export const IMPORT_STEPS = [
  { key: "choose", number: 1, label: "Choose" },
  { key: "version", number: 2, label: "Version and tasks" },
  { key: "check", number: 3, label: "Check and lock" },
];

export const BENCHMARK_COPY = {
  importButton: "Import benchmark",
  dialogTitle: "Import public benchmark",
  lockSectionTitle: "Lock as a release",
  discardTitle: "Discard this import?",
  discardBody:
    "The benchmark, version, tasks and check results you set up here won't be kept. You'll start again from the beginning.",
  discardConfirm: "Discard",
  dialogSubtitle:
    "Import a pinned upstream benchmark, verify score parity against its own grader, and lock it as a release.",
  viewerImport: "You don't have permission to import benchmarks.",
  subsetSuffix: "scores are for this subset, not the full benchmark",
  testOnlyLabel: "Test-only",
  testOnlyMessage: "Scores agents, never trains them.",
  parityIntro: (name) =>
    `We run the benchmark here and score it with ${name}'s own grader. Before it's ready, a pinned reference run must score the same here as upstream, including a task it's known to fail.`,
  officialScoreTitle: "Official score",
  officialScoreNote:
    "Scored only by the benchmark's own grader, separate from Future AGI evaluations. Not comparable to official leaderboard scores.",
  extraEvalsTitle: "Future AGI evaluations",
  extraEvalsNote:
    "Extra evaluations score this run separately and never change its official benchmark score.",
  upstreamUpdateSummary:
    "Importing creates a new locked release; old scores stay.",
  parityQueuedE2B: "Waiting for a sandbox…",
  parityProvisioningE2B: "Preparing a sandbox…",
  parityRunningE2B: "Running the parity check…",
  parityFailedE2B: "Parity check failed.",
  parityCanceledE2B: "Parity check was canceled.",
  lockQueuedE2B: "Waiting for a sandbox to seal the locked release…",
  lockProvisioningE2B: "Preparing a sandbox to seal the locked release…",
  lockRunningE2B: "Sealing the locked release…",
  lockFailedE2B: "Sealing the locked release failed.",
  lockCanceledE2B: "Sealing the locked release was canceled.",
  pollTimeout:
    "Timed out waiting for the sandbox to report back. The job may still be running — click Retry to check again.",
  backgroundProgressToast:
    "Still importing in the background. We'll show it here when it's ready.",
  resumingImport: "Loading import progress…",
  selectedHiddenByFilter: "Selected · hidden by filter",
  emptyFilterNotice: "No benchmarks match your current filter.",
  connectAgentCta: "Connect your agent",
  connectAgentToRun: "Connect your agent first to run this benchmark.",
  unconnectedSubtitle:
    "Public benchmark environment · Connect your agent to run",
  unconnectedAgentBody:
    "Connect your agent to run and score it on this benchmark.",
  unconnectedDescription:
    "Locked public benchmark environment. Connect your agent to measure it against the benchmark's own grader.",
  viewerConnect: "Viewers can't attach an agent to this benchmark.",
  needsAgentLabel: "Needs agent",
  needsAgentTooltip: "Connect your agent to run this benchmark.",
};

/**
 * Whether an environment is an imported public benchmark release still on its
 * synthetic placeholder runner (no real user agent has been connected yet).
 */
export function isUnconnectedBenchmarkEnv(env) {
  return (
    Boolean(env?.benchmarkRelease?.isLocked) &&
    env?.source?.kind === "public_benchmark"
  );
}

/**
 * Whether a locked public benchmark environment is still waiting for its
 * §6 detail `source` payload to arrive (prevents Run flicker before source loads).
 */
export function isBenchmarkSourcePending(env) {
  return Boolean(env?.benchmarkRelease?.isLocked) && !env?.source;
}

/**
 * Whether a locked public benchmark environment should be treated as awaiting
 * an attached user agent (either confirmed unconnected or source still loading).
 */
export function isBenchmarkAwaitingAgent(env) {
  return isUnconnectedBenchmarkEnv(env) || isBenchmarkSourcePending(env);
}

export function metricLabelForRepeats(repeats) {
  return repeats === 1 ? "pass@1" : `pass^${repeats}`;
}

export function resolveMetricLabel(repeats, metricName) {
  if (repeats == null) {
    return metricName || "—";
  }
  return metricName === "pass^k"
    ? `pass^${repeats}`
    : metricName || metricLabelForRepeats(repeats);
}

export function formatRepeatsMetric(repeats, metricName) {
  if (repeats == null) {
    return metricName || "—";
  }
  const resolved = resolveMetricLabel(repeats, metricName);
  return `${repeats} (${resolved})`;
}

/**
 * Turn raw snake_case benchmark domain/category identifiers (e.g.
 * "grade_school_math", "code_generation") into readable labels while leaving
 * already-humanized strings untouched.
 */
export function humanizeCategoryLabel(value) {
  if (typeof value !== "string") return value;
  const trimmed = value.trim();
  if (!trimmed) return value;
  if (!/^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$/.test(trimmed)) {
    return trimmed;
  }
  const words = trimmed.split("_").filter(Boolean);
  if (!words.length) return trimmed;
  const ACRONYMS = new Set(["sql", "api", "mcp", "ctf", "swe", "cli", "qa", "rl", "ui", "os"]);
  return words
    .map((word, index) => {
      if (ACRONYMS.has(word)) return word.toUpperCase();
      if (index === 0) return word.charAt(0).toUpperCase() + word.slice(1);
      return word;
    })
    .join(" ");
}

function humanizeInlineIdentifiers(text) {
  if (typeof text !== "string") return text;
  return text.replace(/\b[a-z0-9]+(?:_[a-z0-9]+)+\b/g, (token) =>
    token.replace(/_/g, " "),
  );
}

export function subsetNoticeOf({ isSubset, subsetLabel, count, total }) {
  if (!isSubset) return null;
  const label =
    (subsetLabel && humanizeInlineIdentifiers(subsetLabel)) ||
    (count != null && total != null
      ? `Subset · ${count} of ${total} tasks`
      : "Subset");
  return `${label} — ${BENCHMARK_COPY.subsetSuffix}`;
}

export function paritySummaryOf(parity) {
  if (!parity) return "";
  const matched = parity.matched ?? 0;
  const total = parity.total ?? 0;
  const known = parity.knownFailures ?? 0;
  const knownLabel =
    known === 1 ? "1 known failure" : `${known} known failures`;
  const refPart = parity.referenceAgent ? ` on ${parity.referenceAgent}` : "";
  return `${matched} of ${total} tasks score the same as upstream${refPart}, including ${knownLabel}`;
}

// The counts behind a locked release's "Matched" badge, without the verdict.
export function lockedParityDetailOf(parity) {
  if (!parity) return "";
  const matched = parity.matched ?? 0;
  const total = parity.total ?? 0;
  const known = parity.knownFailures ?? 0;
  const knownLabel =
    known === 1 ? "1 known failure" : `${known} known failures`;
  return `${matched} of ${total}, including ${knownLabel}`;
}

export function lockedParitySummaryOf(parity) {
  if (!parity) return "";
  return `Matched · ${lockedParityDetailOf(parity)}`;
}

export const BENCHMARK_CATEGORIES = [
  { id: "all", label: "All" },
  { id: "customer_service", label: "Customer & Tool Worlds" },
  { id: "function_calling", label: "Function Calling" },
  { id: "coding_swe", label: "Coding & SWE" },
  { id: "terminal_cli", label: "Terminal & CLI" },
  { id: "reasoning_math", label: "Reasoning & Math" },
];

const BENCHMARK_CATEGORY_LABELS = Object.fromEntries(
  BENCHMARK_CATEGORIES.map((category) => [category.id, category.label]),
);

export function categoryLabelOf(category) {
  if (!category) return null;
  return BENCHMARK_CATEGORY_LABELS[category] || null;
}

export const GRADER_KIND_LABELS = {
  tau_bench_db_hash: "τ-bench DB-hash grader",
  tau2_dual_control: "τ²-bench dual-control grader",
  bfcl_ast: "BFCL AST grader",
  bfcl_multi_turn_state: "BFCL multi-turn state grader",
  toolbench_exec: "ToolBench API execution grader",
  symbolic_verifier: "Symbolic verifier",
  numeric_exact: "Canonical numeric verifier",
  math_symbolic: "Symbolic math verifier",
  code_sandbox_tests: "Isolated code test harness",
  terminal_bench_container_tests: "Terminal test suite",
  terminal_bench_pytest: "Terminal test suite",
  ctf_flag_verifier: "CTF flag verifier",
  swe_repo_patch_tests: "SWE FAIL_TO_PASS / PASS_TO_PASS",
};

export function graderLabelOf(graderKind, fallbackLabel = null) {
  if (fallbackLabel) return fallbackLabel;
  if (!graderKind) return null;
  return GRADER_KIND_LABELS[graderKind] || null;
}

const KNOWN_BENCHMARK_CATEGORY_IDS = new Set(
  BENCHMARK_CATEGORIES.filter((category) => category.id !== "all").map(
    (category) => category.id,
  ),
);

const GRADER_KIND_TO_CATEGORY = {
  tau_bench_db_hash: "customer_service",
  tau2_dual_control: "customer_service",
  bfcl_ast: "function_calling",
  bfcl_multi_turn_state: "function_calling",
  toolbench_exec: "function_calling",
  symbolic_verifier: "reasoning_math",
  numeric_exact: "reasoning_math",
  math_symbolic: "reasoning_math",
  code_sandbox_tests: "coding_swe",
  swe_repo_patch_tests: "coding_swe",
  terminal_bench_container_tests: "terminal_cli",
  terminal_bench_pytest: "terminal_cli",
  ctf_flag_verifier: "terminal_cli",
};

const WORLD_RUNTIME_TO_CATEGORY = {
  tau_bench_world: "customer_service",
  tau2_bench_world: "customer_service",
  function_calling_world: "function_calling",
  verifiable_reasoning_world: "reasoning_math",
  container_shell_world: "terminal_cli",
  swe_repo_patch_world: "coding_swe",
};

export function inferBenchmarkCategory(entry) {
  if (!entry || typeof entry !== "object") return null;
  if (entry.category === "custom") return null;
  if (entry.category && KNOWN_BENCHMARK_CATEGORY_IDS.has(entry.category)) {
    return entry.category;
  }
  if (entry.graderKind && GRADER_KIND_TO_CATEGORY[entry.graderKind]) {
    return GRADER_KIND_TO_CATEGORY[entry.graderKind];
  }
  if (entry.worldRuntime && WORLD_RUNTIME_TO_CATEGORY[entry.worldRuntime]) {
    return WORLD_RUNTIME_TO_CATEGORY[entry.worldRuntime];
  }
  return null;
}

const VERIFICATION_MODE_LABELS = {
  live_upstream_world_replay: "Live upstream world replay",
  pinned_reference_replay: "Pinned reference replay",
  pinned_reference_trajectory_replay: "Pinned reference replay",
  bundled_reference_suite: "Bundled reference suite",
};

export const VERIFICATION_MODE_DESCRIPTIONS = {
  live_upstream_world_replay:
    "Replays the pinned upstream benchmark world live in an isolated sandbox and verifies exact score parity.",
  pinned_reference_replay:
    "Replays pinned reference trajectories through the benchmark's own grader in an isolated sandbox to confirm score parity.",
  pinned_reference_trajectory_replay:
    "Replays pinned reference trajectories through the benchmark's own grader in an isolated sandbox to confirm score parity.",
  bundled_reference_suite:
    "Runs the benchmark's bundled reference tasks and grader inside an isolated sandbox to confirm parity before locking.",
};

const SOURCE_MODE_LABELS = {
  upstream_checkout: "Upstream checkout",
  pinned_archive: "Pinned archive",
  bundled_fixtures: "Pinned reference fixtures",
  bundled_reference_suite: "Bundled reference suite",
};

const WORLD_RUNTIME_LABELS = {
  tau_bench_world: "τ-bench world",
  tau2_bench_world: "τ²-bench world",
  function_calling_world: "Function-calling world",
  verifiable_reasoning_world: "Verifiable reasoning sandbox",
  container_shell_world: "Isolated shell workspace",
  swe_repo_patch_world: "Git repo-patch sandbox",
};

export const WORLD_RUNTIME_DESCRIPTIONS = {
  tau_bench_world:
    "Stateful τ-bench tool world with deterministic database-hash verification (tau_bench_world).",
  tau2_bench_world:
    "Dual-control τ²-bench world where both agent and user execute tools against shared state (tau2_bench_world).",
  function_calling_world:
    "Structured tool-call runtime grading AST signatures, arguments, and multi-turn API state (function_calling_world).",
  verifiable_reasoning_world:
    "Deterministic reasoning and code-execution sandbox with symbolic, numeric, or unit-test verifiers (verifiable_reasoning_world).",
  container_shell_world:
    "Isolated shell workspace running terminal commands and filesystem or CTF verification tests (container_shell_world).",
  swe_repo_patch_world:
    "Git repository sandbox applying agent patches and running FAIL_TO_PASS and PASS_TO_PASS test suites (swe_repo_patch_world).",
};

const BENCHMARK_JOB_STATUS_LABELS = {
  received: "Received",
  queued: "Queued",
  waiting_for_capacity: "Waiting for capacity",
  admitted: "Admitted",
  provisioning: "Provisioning",
  running: "Running",
  finalizing: "Finalizing",
  cleaning_up: "Cleaning up",
  retry_wait: "Retrying",
  completed: "Completed",
  failed: "Failed",
  canceled: "Canceled",
  parked: "Parked",
};

export function benchmarkJobStatusLabelOf(status) {
  if (!status) return null;
  return BENCHMARK_JOB_STATUS_LABELS[status] || null;
}

// Plain-language import progress steps (TH-14318), in order. The parity job
// covers the first three; locking is the build.
export const IMPORT_PROGRESS_STEPS = [
  "Adapting tasks",
  "Setting up graders",
  "Preparing the run environment",
  "Building the environment",
];

const PARITY_STATUS_STEP = {
  received: 0,
  queued: 0,
  waiting_for_capacity: 0,
  admitted: 1,
};

function importProgressLine(index) {
  return `Step ${index + 1} of ${IMPORT_PROGRESS_STEPS.length} · ${IMPORT_PROGRESS_STEPS[index]}…`;
}

export function parityProgressCopyOf(status) {
  if (!status) return importProgressLine(0);
  return importProgressLine(PARITY_STATUS_STEP[status] ?? 2);
}

export function lockProgressCopyOf() {
  return importProgressLine(IMPORT_PROGRESS_STEPS.length - 1);
}

// Maps known verification modes to canonical copy and formats unknown non-empty
// snake_case values into sentence case so novel backend modes remain visible.
export function verificationModeLabelOf(mode) {
  if (!mode) return null;
  if (VERIFICATION_MODE_LABELS[mode]) {
    return VERIFICATION_MODE_LABELS[mode];
  }
  const normalized = String(mode).replace(/_/g, " ").trim();
  return normalized
    ? `${normalized.charAt(0).toUpperCase()}${normalized.slice(1)}`
    : null;
}

// Maps known source modes to canonical copy; intentionally returns null for
// unrecognized values so internal source identifiers stay hidden.
export function sourceModeLabelOf(mode) {
  if (!mode) return null;
  return SOURCE_MODE_LABELS[mode] || null;
}

// Maps known world runtime keys to human-readable labels; returns null for
// empty or unknown runtimes so callers can choose whether to fall back.
export function worldRuntimeLabelOf(runtime) {
  if (!runtime) return null;
  return WORLD_RUNTIME_LABELS[runtime] || null;
}

export function verificationModeDescriptionOf(mode) {
  if (!mode) return null;
  return VERIFICATION_MODE_DESCRIPTIONS[mode] || null;
}

export function worldRuntimeDescriptionOf(runtime) {
  if (!runtime) return null;
  return WORLD_RUNTIME_DESCRIPTIONS[runtime] || null;
}

export function splitCountsOf(splits) {
  if (!splits || typeof splits !== "object") return null;
  const train = Number.isFinite(splits.train) ? splits.train : 0;
  const validation = Number.isFinite(splits.validation) ? splits.validation : 0;
  const hasTest = Number.isFinite(splits.test);
  if (train > 0) {
    const testCount = hasTest ? splits.test : 0;
    if (validation > 0) {
      return `Train ${train} · Validation ${validation} · Test ${testCount}`;
    }
    return `Train ${train} · Test ${testCount}`;
  }
  if (validation > 0) {
    return hasTest
      ? `${validation} validation · ${splits.test} test`
      : `${validation} validation`;
  }
  if (hasTest) {
    return `${splits.test} test`;
  }
  return null;
}

export function splitsSummaryOf(splits, testOnly) {
  const counts = splitCountsOf(splits);
  const train = Number.isFinite(splits?.train) ? splits.train : 0;
  if (testOnly || !splits || train === 0) {
    return counts
      ? `${BENCHMARK_COPY.testOnlyLabel} (${counts})`
      : BENCHMARK_COPY.testOnlyLabel;
  }
  return counts || BENCHMARK_COPY.testOnlyLabel;
}

export function frozenSummaryOf(release) {
  if (!release) return "";
  if (release.frozenSummary) return release.frozenSummary;
  const resolvedGrader = graderLabelOf(release.graderKind, release.graderLabel);
  const parts = [
    release.releaseId && `Release ${release.releaseId}`,
    release.upstream &&
      release.upstreamRevision &&
      `${release.upstream} @ ${release.upstreamRevision}`,
    resolvedGrader && `Grader: ${resolvedGrader}`,
    release.repeats &&
      `${release.repeats} repeat${release.repeats === 1 ? "" : "s"}`,
  ].filter(Boolean);
  return parts.length
    ? `Locked benchmark release (${parts.join(" · ")}). Tasks, grader, and repeats are frozen so scores stay comparable.`
    : "Locked benchmark release. Tasks, grader, and repeats are frozen so scores stay comparable.";
}
