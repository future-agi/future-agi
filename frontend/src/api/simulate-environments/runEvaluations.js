import { useQuery } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessEnvironmentQuery } from "./environment";

// The evaluations the run page's "Use an evaluation" can score a run with:
// the ones already applied to the environment (its detail's
// `evaluations.selected`, each with the config id) and the platform's others
// the environment may add (`evaluations/available/`, each with a name). Both
// carry `required_keys` and `inputs` ({ key, source, label }). Nothing is
// written by reading them.
const availablePath = (id) =>
  apiPath("/simulate/api/harness-environments/{id}/evaluations/available/", {
    id,
  });

export const availableEvaluationsKey = (environmentId) => [
  "harness-environment-available-evals",
  environmentId,
];

/** The platform evaluations this environment could use, or [] */
export const getAvailableEvaluations = async (environmentId) =>
  (await axios.get(availablePath(environmentId))).data?.evaluations ?? [];

// The page shows a failure where it happened, so the app-wide toast stays quiet.
const QUIET = { errorHandled: true };

/**
 * The environment's applied evaluations and the platform's others, as two
 * lists. The detail is the workspace's own cached read; the available list is
 * read once for the open composer.
 */
export function useOfferedEvaluations(environmentId, { enabled = true } = {}) {
  const detail = useQuery({
    ...harnessEnvironmentQuery(environmentId, { enabled }),
    meta: QUIET,
  });
  const available = useQuery({
    queryKey: availableEvaluationsKey(environmentId),
    queryFn: () => getAvailableEvaluations(environmentId),
    enabled: !!environmentId && enabled,
    meta: QUIET,
  });
  return {
    applied: detail.data?.evaluations?.selected,
    available: available.data,
    isLoading: detail.isLoading || available.isLoading,
    error: detail.error || available.error,
  };
}
