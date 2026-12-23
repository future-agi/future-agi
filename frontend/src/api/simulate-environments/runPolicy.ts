import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import type { SimulationRunPolicyApi } from "src/generated/api-contracts/api.schemas";

const runPolicyPath = () => apiPath("/simulate/api/run-policy/");

export const runPolicyKey = ["simulate-run-policy"] as const;

export const getSimulationRunPolicy = async ({
  signal,
}: { signal?: AbortSignal } = {}): Promise<SimulationRunPolicyApi> =>
  (await axios.get<SimulationRunPolicyApi>(runPolicyPath(), { signal })).data;

export const updateSimulationRunPolicy = async (
  maxRunCredits: number | null,
): Promise<SimulationRunPolicyApi> =>
  (
    await axios.put<SimulationRunPolicyApi>(runPolicyPath(), {
      max_run_credits: maxRunCredits,
    })
  ).data;

export function useSimulationRunPolicy({ enabled = true } = {}) {
  return useQuery<SimulationRunPolicyApi>({
    queryKey: runPolicyKey,
    queryFn: ({ signal }) => getSimulationRunPolicy({ signal }),
    enabled,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useUpdateSimulationRunPolicy() {
  const queryClient = useQueryClient();
  return useMutation<SimulationRunPolicyApi, unknown, number | null>({
    mutationFn: updateSimulationRunPolicy,
    meta: { errorHandled: true },
    onSuccess: (policy) => {
      queryClient.setQueryData(runPolicyKey, policy);
      queryClient.invalidateQueries({ queryKey: ["harness-env-versions"] });
    },
  });
}
