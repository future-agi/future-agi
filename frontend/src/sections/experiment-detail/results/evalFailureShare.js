// A finished experiment whose evals failed read `Completed` in the header
// while every eval cell read `Not scored · the evaluation failed`. The Data
// tab publishes how many eval cells failed (and the first plain reason) and
// the header says so next to its status word.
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

/** `Completed · 3 evals not scored`; the bare label when nothing failed. */
export function withEvalFailures(label, failures) {
  const n = failures?.count ?? 0;
  if (!label || n <= 0) return label;
  return `${label} · ${n} ${n === 1 ? "eval" : "evals"} not scored`;
}

/** The header chip's tooltip: what failed, why, and where to look. */
export function evalFailuresTip(failures) {
  const n = failures?.count ?? 0;
  if (n <= 0) return "";
  return [
    `${n} ${n === 1 ? "eval" : "evals"} failed and ${n === 1 ? "was" : "were"} not scored.`,
    failures.reason,
    "Hover a cell on the Data tab for its reason.",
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
