import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  getModelHubExperimentsV2PairwiseCreateUrl as pairwiseUrl,
  getModelHubExperimentsV2PairwiseSummaryListUrl as summaryUrl,
} from "src/generated/api-contracts/api";
import axios from "src/utils/axios";

export function usePairwise(experimentId, runIds = []) {
  const { user } = useAuthContext();
  const { currentWorkspaceId: workspaceId } = useWorkspace();
  const client = useQueryClient();
  const [run_a, run_b] = runIds;
  const enabled = Boolean(
    experimentId && runIds.length === 2 && run_a !== run_b,
  );
  const queryKey = [
    "pairwise",
    user?.id,
    workspaceId,
    experimentId,
    run_a,
    run_b,
  ];
  const summary = useQuery({
    queryKey,
    enabled: enabled && Boolean(user?.id && workspaceId),
    queryFn: ({ signal }) =>
      axios
        .get(summaryUrl(experimentId, { run_a, run_b }), { signal })
        .then(({ data }) => data),
    meta: { errorHandled: true },
  });
  const save = useMutation({
    mutationFn: ({ row_id, winner }) =>
      axios.post(pairwiseUrl(experimentId), { run_a, run_b, row_id, winner }),
    mutationKey: queryKey,
    onMutate: () => client.cancelQueries({ queryKey }),
    onSuccess: (_, { row_id, winner }) => {
      client.setQueryData(queryKey, (data) => ({
        ...data,
        mine: { ...data?.mine, [row_id]: winner },
      }));
      return client.invalidateQueries({ queryKey });
    },
    meta: { errorHandled: true },
  });
  return { summary, save, enabled };
}
