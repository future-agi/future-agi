// Why an evaluator gave its score. The results read names the text
// `explanation`; the page reads it as `reason`. One row in full always has it;
// a grid page has it only when asked (`reasons=true`), so the grid asks for the
// rows on screen and only while `Eval reasons in cells` is on.
import { useQueries } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { readEnvelope } from "src/api/develop/runs";

/** Rows per read of reasons; keeps the read's address short. */
export const REASON_BLOCK = 50;

/**
 * A score's reason, or null. The text of a failed evaluation is raw server
 * text: it is no reason, and the page words it itself (failedEvalSentence).
 */
export function verdictReason(score) {
  if (score?.reason != null) return score.reason;
  const failed =
    score?.status === "error" || (score?.error_trials > 0 && !(score?.n > 0));
  const text = score?.explanation;
  return !failed && typeof text === "string" && text.trim() ? text : null;
}

const reasonedScores = (scores) =>
  Object.fromEntries(
    Object.entries(scores ?? {}).map(([key, score]) => {
      const reason = verdictReason(score);
      return [key, reason == null ? score : { ...score, reason }];
    }),
  );

/** A row in full in the page's names: `reason` on every score, `trial` on every try. */
export function withReasons(row) {
  if (!row?.results) return row;
  return {
    ...row,
    results: Object.fromEntries(
      Object.entries(row.results).map(([runId, result]) => [
        runId,
        result?.scores || result?.trials_detail
          ? {
              ...result,
              scores: reasonedScores(result.scores),
              ...(Array.isArray(result.trials_detail)
                ? {
                    trials_detail: result.trials_detail.map((t) => ({
                      ...t,
                      trial: t.trial ?? t.trial_number,
                      scores: reasonedScores(t.scores),
                    })),
                  }
                : {}),
            }
          : result,
      ]),
    ),
  };
}

/** `{exampleId: {runId: {metricKey: text}}}` of one block of rows. */
export async function fetchReasons(datasetId, params, signal) {
  const res = await axios.get(
    endpoints.develop.datasetRuns.results(datasetId),
    { params, signal },
  );
  return Object.fromEntries(
    (readEnvelope(res).rows ?? []).map((row) => [
      row.example_id,
      Object.fromEntries(
        Object.entries(row.results ?? {}).map(([runId, result]) => [
          runId,
          Object.fromEntries(
            Object.entries(result?.scores ?? {})
              .map(([key, score]) => [key, verdictReason(score)])
              .filter(([, reason]) => reason),
          ),
        ]),
      ),
    ]),
  );
}

const merged = (results) =>
  Object.assign({}, ...results.map((r) => r.data).filter(Boolean));

/**
 * The reasons of the rows on screen. `blocks` = `[{ids, scored}]`: the rows of
 * each read and how many scores they have, so a running run's new scores are
 * read again. No block, no read.
 */
export function useVisibleReasons(datasetId, runIds, blocks) {
  return useQueries({
    queries: blocks.map(({ ids, scored }) => {
      const params = {
        runs: (runIds ?? []).join(","),
        baseline: "none",
        filters: JSON.stringify([{ type: "rows", ids }]),
        reasons: true,
        page: 0,
        page_size: REASON_BLOCK,
      };
      return {
        queryKey: [
          "develop",
          "run-results",
          datasetId,
          "reasons",
          params,
          scored,
        ],
        queryFn: ({ signal }) => fetchReasons(datasetId, params, signal),
        // The scores stay on screen without their reasons; no error toast.
        meta: { errorHandled: true },
      };
    }),
    combine: merged,
  });
}
