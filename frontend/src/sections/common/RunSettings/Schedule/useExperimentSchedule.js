import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

const key = (id) => ["experiment-schedule", id];

export function useExperimentSchedule(experimentId) {
  return useQuery({
    queryKey: key(experimentId),
    enabled: Boolean(experimentId),
    queryFn: async () => {
      const { data } = await axios.get(
        endpoints.develop.experiment.schedule(experimentId),
      );
      return data?.result;
    },
  });
}

export function useSaveExperimentSchedule(experimentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body) => {
      const { data } = await axios.put(
        endpoints.develop.experiment.schedule(experimentId),
        body,
      );
      return data?.result;
    },
    onSuccess: (result) => qc.setQueryData(key(experimentId), result),
  });
}
