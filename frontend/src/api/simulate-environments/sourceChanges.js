import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import { sourceSummaryKey } from "./sourceImports";
import { refreshFollowers } from "./versions";

// What a file changed since the environment's copy of it was made.
const changesPath = (envId, sourceId) =>
  uncontractedApiPath(
    "/simulate/api/harness-environments/{id}/sources/{source_id}/changes/",
    { id: envId, source_id: sourceId },
  );
const acceptPath = (envId, sourceId) =>
  uncontractedApiPath(
    "/simulate/api/harness-environments/{id}/sources/{source_id}/changes/accept/",
    { id: envId, source_id: sourceId },
  );

// Under the sources prefix, so whatever refreshes the list refreshes this too.
const sourceChangesKey = (envId, sourceId) => [
  ...sourceSummaryKey(envId),
  sourceId,
  "changes",
];

export const useSourceChanges = (envId, sourceId) =>
  useQuery({
    queryKey: sourceChangesKey(envId, sourceId),
    queryFn: async ({ signal }) =>
      (await axios.get(changesPath(envId, sourceId), { signal })).data,
    enabled: Boolean(envId && sourceId),
    meta: { errorHandled: true },
  });

/**
 * Saves the accepted changes as new versions: an environment version for the
 * rules and rows, a scenario version for the scenarios they touch. Answers
 * `{ environment_version, suite_version }`, null for the one not needed.
 */
export function useAcceptSourceChanges(envId, sourceId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    /** @param {{ accepted: string[], expectedVersionId: string }} vars */
    mutationFn: async ({ accepted, expectedVersionId }) =>
      (
        await axios.post(acceptPath(envId, sourceId), {
          accepted,
          expected_environment_version_id: expectedVersionId,
        })
      ).data,
    onSuccess: () => refreshFollowers(queryClient, envId),
  });
}
