export const RELIABILITY_VERDICT = Object.freeze({
  FAILED: "failed",
  FLAKY: "flaky",
});

export const RUN_AGAIN_COPY = Object.freeze({
  buttonLabel: "Run again",
  failedLabel: (count) =>
    count != null && count > 0 ? `Re-run failed (${count})` : "Re-run failed",
  flakyLabel: (count) =>
    count > 0 ? `Re-run flaky (${count})` : "Re-run flaky",
  failedHint: Object.freeze({
    untickable: "This run can only be re-run in full",
    none: "No failed scenarios in this run",
    ready: "Re-run only the scenarios that failed",
  }),
  flakyHint: Object.freeze({
    untickable: "This run can only be re-run in full",
    needsTrials: "Needs repeat trials to detect flaky scenarios",
    none: "No flaky scenarios in this run",
    ready: "Re-run scenarios with mixed trial results",
  }),
  noFailedToast: "No failed scenarios to re-run.",
  failedReadErrorToast: "Could not read failed scenarios. Try again.",
  reevaluateLabel: "Re-evaluate",
  reevaluateHint: "Run evaluations again without re-running calls",
  rerunAllLabel: "Re-run all",
  rerunAllHint: "Run every scenario from this run again",
  rerunAllSameVersionsLabel: "Run all again · same versions",
  rerunAllSameVersionsHint:
    "Run every scenario with this run's pinned versions",
  rerunAllCurrentVersionsLabel: "Run all with current versions",
  rerunAllCurrentVersionsHint:
    "Run every scenario with the environment's current versions",
  unfinishedWorkHeader: "Unfinished work",
  retryInterruptedLabel: (count) => `Retry ${count} interrupted`,
  retryInterruptedHint:
    "Restart unfinished trials in place without re-running finished ones",
});

export const RETRY_INTERRUPTED_COPY = Object.freeze({
  title: (
    count,
    { interruptedCount = null, notStartedCount = null } = {},
  ) => {
    const hasValidBreakdown =
      typeof interruptedCount === "number" &&
      typeof notStartedCount === "number" &&
      interruptedCount >= 0 &&
      notStartedCount >= 0 &&
      interruptedCount + notStartedCount > 0 &&
      (count == null || interruptedCount + notStartedCount === count);
    if (hasValidBreakdown) {
      if (interruptedCount > 0 && notStartedCount > 0) {
        const total = interruptedCount + notStartedCount;
        return `Retry ${total} unfinished (${interruptedCount} interrupted, ${notStartedCount} not started)?`;
      }
      if (interruptedCount > 0) {
        return `Retry ${interruptedCount} interrupted?`;
      }
      return `Retry ${notStartedCount} not started?`;
    }
    return count != null
      ? `Retry ${count} unfinished?`
      : "Retry unfinished trials?";
  },
  leadWithFinished: (finishedCount, unfinishedCount = 2) => {
    const restartSentence =
      unfinishedCount === 1
        ? "This restarts from its seed."
        : "These restart from their seed.";
    return finishedCount === 1
      ? `${restartSentence} The 1 that finished isn't charged again.`
      : `${restartSentence} The ${finishedCount} that finished aren't charged again.`;
  },
  leadWithoutFinished: (unfinishedCount = 2) =>
    unfinishedCount === 1
      ? "This restarts from its seed."
      : "These restart from their seed.",
  trialLabel: (scenarioName, trialIndex) =>
    `${scenarioName} · Trial ${trialIndex}`,
  loading: "Checking which trials will restart…",
  loadErrorTitle: "Couldn't load the retry plan",
  loadErrorFallback: "Try again to see which trials will restart.",
  retryLoadButton: "Try again",
  emptyUnfinished: "There are no unfinished trials left to retry.",
  externalToolsWarningTitle: "Live-system tools may act again",
  externalToolsWarningBody: (unfinishedCount = 2) =>
    unfinishedCount === 1
      ? "Retrying restarts this trial from its seed. These live-system tools could act again:"
      : "Retrying restarts these trials from their seed. These live-system tools could act again:",
  confirmLabel: (count) => (count != null ? `Retry ${count}` : "Retry"),
  confirmingLabel: "Retrying…",
});
