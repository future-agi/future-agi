import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export const otlpForwardingKey = (projectId) => [
  "project-otlp-forwarding",
  projectId,
];

const unwrap = (response) => response?.data?.result ?? response?.data;

export const useGetOtlpForwarding = (projectId) =>
  useQuery({
    queryKey: otlpForwardingKey(projectId),
    queryFn: () => axios.get(endpoints.project.otlpForwarding(projectId)),
    select: unwrap,
    enabled: Boolean(projectId),
  });

export const useSaveOtlpForwarding = (projectId) => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) =>
      unwrap(
        await axios.put(endpoints.project.otlpForwarding(projectId), payload),
      ),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: otlpForwardingKey(projectId) }),
  });
};

export const useTestOtlpForwarding = (projectId) =>
  useMutation({
    mutationFn: async () =>
      unwrap(await axios.post(endpoints.project.otlpForwardingTest(projectId))),
  });
