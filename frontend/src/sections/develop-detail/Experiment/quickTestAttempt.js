// The attempt of a quick test, read back once its run is over.
//
// The run detail read (the run by its id, not a page of the dataset's runs)
// says when the run is over: once its outcome is terminal. R3 (that run alone, baseline none, one example in full) holds the
// attempt: cell = rows[0].results[run_id], trial = cell.trials_detail[0], and
// summary.metrics name the evals.
import {
  TERMINAL_STATUSES,
  runOutcomeKey,
} from "src/sections/common/Runs/runStatus";
import { failedEvalSentence } from "src/sections/experiment-detail/results/cells/cellCommon";
import { outputTextOrNull } from "src/sections/experiment-detail/results/outputText";

/** About once a second: a try is one row, so it ends in seconds. */
export const QUICK_TEST_POLL_MS = 1000;
// The poll gives up after this long when the run never finishes or appears.
export const QUICK_TEST_POLL_DEADLINE_MS = 120000;

/**
 * The run as the outcome reads it (runStatus.runOutcomeKey) from the run
 * detail read: its status and, from the item counts, how many rows errored.
 */
export const quickTestRunOf = (header) => {
  if (!header || typeof header !== "object") return null;
  const counts = header.item_counts ?? {};
  const failed = Number(counts.failed) || 0;
  const done = (Number(counts.completed) || 0) + failed;
  return {
    run_id: header.id,
    status: header.status,
    progress: { errors: failed, done },
  };
};

/** True once the run's real outcome (runStatus.runOutcomeKey) is terminal. */
export const isQuickTestDone = (run) =>
  Boolean(run) && TERMINAL_STATUSES.includes(runOutcomeKey(run));

/** The run's cell of the one R3 row. */
export const quickTestCellOf = (result, runId) =>
  result?.rows?.[0]?.results?.[runId] ?? null;

const EVAL_TYPES = ["eval", "check"];
const errorText = (error) =>
  typeof error === "string" ? error : error?.message ?? null;

/**
 * The attempt TryOnOneRow shows (r2Shapes.js QUICK_TEST_ATTEMPT) from the full
 * R3 cell and the read's summary.
 */
export function quickTestAttemptOf(cell, summary) {
  const trial = cell?.trials_detail?.[0] ?? {};
  return {
    // An agent stores its output ports ({"<port>": "..."}), not a string.
    output: outputTextOrNull(trial.output ?? cell?.output),
    error: errorText(cell?.error) ?? errorText(trial.error),
    trace_id: trial.trace_id ?? cell?.trace_ids?.[0] ?? null,
    trace_summary: cell?.trace_summary?.[0] ?? null,
    cost_usd: trial.cost_usd ?? cell?.cost_usd ?? null,
    wall_ms: trial.wall_ms ?? cell?.latency_ms ?? null,
    evals: (summary?.metrics ?? [])
      .filter((m) => EVAL_TYPES.includes(m?.type))
      .map((m) => {
        const score = trial.scores?.[m.key];
        return {
          key: m.key,
          name: m.name,
          type: m.type,
          passed: score?.passed ?? null,
          // A failed evaluation's stored text is raw: never shown as is.
          reason:
            score?.status === "error"
              ? failedEvalSentence(score.explanation) ??
                "The evaluation failed."
              : score?.explanation ?? null,
        };
      }),
  };
}
