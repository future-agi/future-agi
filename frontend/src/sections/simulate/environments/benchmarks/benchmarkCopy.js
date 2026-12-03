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

export function splitsSummaryOf(splits, testOnly) {
  if (testOnly || !splits || (splits.train ?? 0) === 0) {
    const testCount = splits?.test;
    return testCount != null
      ? `${BENCHMARK_COPY.testOnlyLabel} (${testCount} test)`
      : BENCHMARK_COPY.testOnlyLabel;
  }
  return `Train ${splits.train} · Test ${splits.test}`;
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
