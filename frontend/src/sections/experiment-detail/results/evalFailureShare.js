// A finished experiment whose evals failed read `Completed` in the header
// while every eval cell read `Not scored · the evaluation failed`. The status
// says how many scores are missing, from the runs' own counts, and why; a
// reason the runs do not send comes from the failed eval cells the Data tab
// publishes.
import { getRunStatus } from "src/sections/common/Runs/runStatus";
import { create } from "src/utils/zustand";
import { failedEvalSentence } from "./cells/cellCommon";

const isFailed = (score) =>
  !!score &&
  (score.value ?? null) == null &&
  !score.override &&
  !score.display &&
  score.error_trials > 0;

/**
 * Pure: failed eval cells of the shown runs, and the first plain reason.
 * @param {object[]} rows  results rows
 * @param {string[]} runIds  the runs the grid shows
 * @returns {{count: number, reason: string|null}}
 */
export function evalFailures(rows, runIds) {
  let count = 0;
  let reason = null;
  (rows ?? []).forEach((row) => {
    (runIds ?? []).forEach((runId) => {
      const scores = row?.results?.[runId]?.scores ?? {};
      Object.values(scores).forEach((score) => {
        if (!isFailed(score)) return;
        count += 1;
        if (!reason) reason = failedEvalSentence(score.explanation) || null;
      });
    });
  });
  return { count, reason };
}

/**
 * Pure: the scores the finished runs are missing, and why. Each run counts its
 * own (`progress.scores_failed`, results_grid.failed_scores), so every list
 * and tab can say it, not only the rows the Data tab has loaded.
 * @param {object[]} runs  canonical runs
 * @returns {{count: number, reason: string|null}}
 */
export function missingScoresOf(runs) {
  let count = 0;
  let reason = null;
  (runs ?? []).forEach((run) => {
    const n = run?.progress?.scores_failed;
    if (!(n > 0)) return;
    if (!["Completed", "PartialCompleted"].includes(getRunStatus(run).key))
      return;
    count += n;
    if (!reason) reason = failedEvalSentence(run.progress.scores_failed_reason);
  });
  return { count, reason };
}

/** `3 scores missing`; "" when none is. */
export function missingScoresText(failures) {
  const n = failures?.count ?? 0;
  return n > 0 ? `${n} ${n === 1 ? "score" : "scores"} missing` : "";
}

/** `Completed · 3 scores missing`; the bare label when nothing failed. */
export function withEvalFailures(label, failures) {
  const text = missingScoresText(failures);
  return label && text ? `${label} · ${text}` : label;
}

/** A status tooltip's words: what is missing, why, and how to get it. */
export function evalFailuresTip(failures) {
  const n = failures?.count ?? 0;
  if (n <= 0) return "";
  return [
    `${n} ${n === 1 ? "score is" : "scores are"} missing.`,
    failures.reason,
    `Get ${n === 1 ? "it" : "them"} on the experiment's Data tab: open the menu of the evaluator's column and choose Re-score this eval.`,
  ]
    .filter(Boolean)
    .join(" ");
}

export const useEvalFailures = create((set) => ({
  byExperiment: {},
  publish: (experimentId, failures) =>
    set((s) => {
      const prev = s.byExperiment[experimentId];
      if (prev?.count === failures?.count && prev?.reason === failures?.reason)
        return s;
      return { byExperiment: { ...s.byExperiment, [experimentId]: failures } };
    }),
  clear: (experimentId) =>
    set((s) => {
      if (!(experimentId in s.byExperiment)) return s;
      const next = { ...s.byExperiment };
      delete next[experimentId];
      return { byExperiment: next };
    }),
}));
