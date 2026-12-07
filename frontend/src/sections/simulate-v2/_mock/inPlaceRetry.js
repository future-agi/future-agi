/*
  Retry interrupted, in place (product decision, 6 Dec): to the user a retry
  is the SAME run — Run 3 goes back to Running, then finishes with every trial
  in one results page. It is not a run of its own, so it has no row in
  `envState.runs`.

  Why this shape (rather than a hidden continuation run, or replaying the
  original id in the live view): the retry plays on its own live URL with its
  own seed, but its record lives *inside* the original run as `retries`. Every
  list reads `envState.runs`, so there is nothing to hide and no second row or
  ordinal can leak; the original's results rebuild its tasks from its own seed
  plus each finished retry (`mergeRetries`, called by rebuildRun), so Compare,
  Analytics and the Runs table all read the merged run with no special cases.

    run.retries   [{ id, scenarioIds, repeats, startedAt, finishedAt?,
                     notStarted? }]   — the live URL's id is the retry's id
    run.stopHistory  earlier stops, kept when a retry clears or replaces them
*/

/** Retries that ran to the end (or were stopped), oldest first. */
export const finishedRetriesOf = (run) =>
  (run?.retries || []).filter((r) => r.finishedAt);

/** Scenario ids a finished retry took over (its own unstarted ones excepted). */
export const retriedByRetriesOf = (run) => [
  ...new Set(
    finishedRetriesOf(run).flatMap((r) =>
      (r.scenarioIds || []).filter((id) => !(r.notStarted || []).includes(id)),
    ),
  ),
];

/** How many scenarios were retried — the "N retried" in the header. */
export const retriedCountOf = (run) => retriedByRetriesOf(run).length;

/* A retry as a run of its own scenarios, for rebuildRun. */
const retryRunOf = (run, r) => ({
  ...run,
  id: r.id,
  scenarioIds: r.scenarioIds,
  repeats: r.repeats || run.repeats,
  retries: undefined,
  replaySeed: undefined,
  stop: undefined,
  budget: { notStarted: r.notStarted || [] },
});

/**
 * The original's tasks with the retried scenarios swapped for what the retry
 * produced, in the run's own scenario order. `rebuild(run)` rebuilds tasks.
 */
export const mergeRetries = (run, base, rebuild) => {
  const done = finishedRetriesOf(run);
  if (!done.length) return base;
  const retried = new Set(done.flatMap((r) => r.scenarioIds || []));
  const idOf = (t) => t.scenarioId || t.id;
  const merged = [
    ...base.filter((t) => !retried.has(idOf(t))),
    ...done.flatMap((r, i) =>
      rebuild(retryRunOf(run, r))
        .filter((t) => (r.scenarioIds || []).includes(idOf(t)))
        .map((t) => ({ ...t, attempt: i + 2 })),
    ),
  ];
  const order = new Map((run.scenarioIds || []).map((id, i) => [id, i]));
  return merged.sort(
    (a, b) => (order.get(idOf(a)) ?? 1e6) - (order.get(idOf(b)) ?? 1e6),
  );
};

/** " · attempt 2" for a retried trial, else "". */
export const attemptTail = (attempt) =>
  attempt > 1 ? ` · attempt ${attempt}` : "";

/** The patch written when a retry starts: its record, and the stop kept. */
export const retryStartPatch = (orig, { id, scenarioIds, repeats }) => {
  const others = (orig.retries || []).filter((r) => r.id !== id);
  const history = orig.stopHistory || [];
  const keep =
    orig.stop && !history.some((s) => s.requestedAt === orig.stop.requestedAt)
      ? [...history, orig.stop]
      : history;
  return {
    id: orig.id,
    retries: [
      ...others,
      { id, scenarioIds, repeats, startedAt: new Date().toISOString() },
    ],
    stopHistory: keep,
  };
};

/**
 * The patch written when a retry ends. `stats` are the retry's own counts;
 * `stop` is set when the retry itself was stopped (then the run stays
 * stopped, with only what never started left to retry).
 */
export const retryFinishPatch = (
  orig,
  { id, stats, notStarted = [], stop = null },
) => {
  const retries = (orig.retries || []).map((r) =>
    r.id === id
      ? { ...r, finishedAt: new Date().toISOString(), notStarted }
      : r,
  );
  const ran = (stats.envTotal ?? stats.total) - (stats.notStarted || 0);
  /* What the original counted before: its own finished scenarios. */
  const total = (orig.total || 0) + ran;
  const passed = (orig.passed || 0) + stats.passed;
  const failed = (orig.failed || 0) + stats.failed;
  const flaky = (orig.flaky || 0) + stats.flaky;
  const unmeasured = (orig.unmeasured || 0) + stats.unmeasured;
  return {
    id: orig.id,
    retries,
    total,
    passed,
    failed,
    flaky,
    unmeasured,
    status:
      total - unmeasured > 0 && failed === 0 && !flaky ? "passed" : "failed",
    stop: stop || null,
    budget: {
      ...(orig.budget || {}),
      notStarted: stop ? notStarted : [],
      stoppedBy: stop ? "stopped" : null,
    },
    label: orig.label?.replace(
      /\d+ scenarios?/,
      `${total} scenario${total === 1 ? "" : "s"}`,
    ),
  };
};
