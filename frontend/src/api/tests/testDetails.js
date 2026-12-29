import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { resetRunAnalysis } from "src/api/simulate-environments/resetRunAnalysis";
import axios, { endpoints } from "src/utils/axios";

export const useRerunTest = (executionId, options) => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (data) =>
      axios.post(endpoints.testExecutions.rerunExecution(executionId), data),
    ...options,
    onSuccess: (response, data, ...rest) => {
      if (data.rerun_type === "call_and_eval")
        resetRunAnalysis(client, executionId);
      return options?.onSuccess?.(response, data, ...rest);
    },
  });
};

export const useGetTestDetail = (testId, options = {}) => {
  return useQuery({
    queryKey: ["test-runs-detail", testId],
    queryFn: () => axios.get(endpoints.runTests.detail(testId)),
    enabled: !!testId,
    select: (data) => data.data,
    ...options,
  });
};

export const useOptimizeTrialPrompts = ({ optimizationId, trialId }) => {
  return useQuery({
    queryKey: ["fix-my-agent-trail-prompts", optimizationId, trialId],
    queryFn: () =>
      axios.get(
        endpoints.optimizeSimulate.getTrailPrompts(optimizationId, trialId),
      ),
    select: (data) => data?.data?.result,
    enabled: !!optimizationId && !!trialId,
  });
};
