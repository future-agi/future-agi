import { useQuery } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";

// The evaluations "Use an evaluation" can score a run's trials with: the ask's
// own listing, decided by the same rule as the check, so nothing it lists is
// refused for its type. Each entry is `{ name, description, eval_config_id,
// inputs: [{ key, label, kind }] }`, the environment's applied ones first
// (they carry its config id), `kind` the one the server proposes or null.
// With the evaluator's code absent the list is empty and `unavailable` says
// why (`{ code, message }`). Nothing is written by reading it.
export const askEvaluationsKey = (executionId) => [
  "simulation-run-ask-evaluations",
  executionId,
];

// The page shows a failure where it happened, so the app-wide toast stays quiet.
const QUIET = { errorHandled: true };

/** The ask's listing for this run: `{ evaluations, unavailable }`. */
export const getAskEvaluations = async (executionId, { signal } = {}) =>
  (
    await axios.get(endpoints.runResultsV3.askEvaluations(executionId), {
      signal,
    })
  ).data;

/** The evaluations an ask about this run can use, read once for the composer. */
export function useAskEvaluations(executionId, { enabled = true } = {}) {
  const query = useQuery({
    queryKey: askEvaluationsKey(executionId),
    queryFn: ({ signal }) => getAskEvaluations(executionId, { signal }),
    enabled: !!executionId && enabled,
    meta: QUIET,
  });
  return {
    evaluations: query.data?.evaluations,
    unavailable: query.data?.unavailable ?? null,
    isLoading: query.isLoading,
    error: query.error,
  };
}
