// Pure copy & formatting helpers for Public Benchmarks (T26).
// Kept free of React components so helpers and UI stay cleanly separated.

export const IMPORT_STEPS = [
  { key: "choose", number: 1, label: "Choose" },
  { key: "version", number: 2, label: "Version and tasks" },
  { key: "check", number: 3, label: "Check" },
  { key: "lock", number: 4, label: "Lock" },
];

export const BENCHMARK_COPY = {
  importButton: "Import benchmark",
  dialogTitle: "Import public benchmark",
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
    "Scored by the benchmark's own grader. Future AGI evaluations below score this run separately and never change its official score.",
  extraEvalsTitle: "Future AGI evaluations",
  extraEvalsNote:
    "Extra evaluations score this run separately and never change its official benchmark score.",
  upstreamUpdateSummary:
    "Importing creates a new locked release; old scores stay.",
  parityQueuedE2B: "Queued for E2B sandbox…",
  parityProvisioningE2B: "Provisioning E2B sandbox…",
  parityRunningE2B: "Running parity in E2B sandbox…",
  parityFailedE2B: "Parity check in E2B sandbox failed.",
  parityCanceledE2B: "Parity check in E2B sandbox was canceled.",
  lockQueuedE2B: "Queued to seal locked release in E2B sandbox…",
  lockProvisioningE2B: "Provisioning E2B sandbox to seal locked release…",
  lockRunningE2B: "Sealing locked release in E2B sandbox…",
  lockFailedE2B: "Sealing locked release in E2B sandbox failed.",
  lockCanceledE2B: "Sealing locked release in E2B sandbox was canceled.",
  pollTimeout:
    "Timed out waiting for E2B sandbox status. The job may still be running — click Retry to check again.",
};

export function metricLabelForRepeats(repeats) {
  return repeats === 1 ? "pass@1" : `pass^${repeats}`;
}

export function formatRepeatsMetric(repeats, metricName) {
  const count = repeats ?? 1;
  const resolved =
    metricName === "pass^k"
      ? `pass^${count}`
      : metricName || metricLabelForRepeats(count);
  return `${count} (${resolved})`;
}

export function subsetNoticeOf({ isSubset, subsetLabel, count, total }) {
  if (!isSubset) return null;
  const label =
    subsetLabel ||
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

export function lockedParitySummaryOf(parity) {
  if (!parity) return "";
  const matched = parity.matched ?? 0;
  const total = parity.total ?? 0;
  const known = parity.knownFailures ?? 0;
  const knownLabel =
    known === 1 ? "1 known failure" : `${known} known failures`;
  return `Matched · ${matched} of ${total}, including ${knownLabel}`;
}

const VERIFICATION_MODE_LABELS = {
  live_upstream_world_replay: "Live upstream world replay",
  pinned_reference_replay: "Pinned reference replay",
};

const SOURCE_MODE_LABELS = {
  upstream_checkout: "Upstream checkout",
  pinned_archive: "Pinned archive",
  bundled_fixtures: "Pinned reference fixtures",
};

const WORLD_RUNTIME_LABELS = {
  tau_bench_world: "τ-bench world",
  tau2_bench_world: "τ²-bench world",
};

const BENCHMARK_JOB_STATUS_LABELS = {
  received: "Received",
  queued: "Queued",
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

export function parityProgressCopyOf(status) {
  if (
    !status ||
    status === "received" ||
    status === "queued" ||
    status === "admitted"
  ) {
    return BENCHMARK_COPY.parityQueuedE2B;
  }
  if (status === "provisioning") {
    return BENCHMARK_COPY.parityProvisioningE2B;
  }
  return BENCHMARK_COPY.parityRunningE2B;
}

export function lockProgressCopyOf(status) {
  if (status === "received" || status === "queued" || status === "admitted") {
    return BENCHMARK_COPY.lockQueuedE2B;
  }
  if (status === "provisioning") {
    return BENCHMARK_COPY.lockProvisioningE2B;
  }
  return BENCHMARK_COPY.lockRunningE2B;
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
  const parts = [
    release.releaseId && `Release ${release.releaseId}`,
    release.upstream &&
      release.upstreamRevision &&
      `${release.upstream} @ ${release.upstreamRevision}`,
    release.graderLabel && `Grader: ${release.graderLabel}`,
    release.repeats &&
      `${release.repeats} repeat${release.repeats === 1 ? "" : "s"}`,
  ].filter(Boolean);
  return parts.length
    ? `Locked benchmark release (${parts.join(" · ")}). Tasks, grader, and repeats are frozen so scores stay comparable.`
    : "Locked benchmark release. Tasks, grader, and repeats are frozen so scores stay comparable.";
}
