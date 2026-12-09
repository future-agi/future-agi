import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export function useEvalVersions(templateId) {
  return useQuery({
    queryKey: ["evals", "versions", templateId],
    queryFn: async () => {
      const { data } = await axios.get(
        endpoints.develop.eval.getEvalVersions(templateId),
      );
      return data?.result;
    },
    enabled: !!templateId,
  });
}

export function useCreateEvalVersion(templateId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload = {}) => {
      const { data } = await axios.post(
        endpoints.develop.eval.createEvalVersion(templateId),
        payload,
      );
      return data?.result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["evals", "versions", templateId],
      });
      queryClient.invalidateQueries({
        queryKey: ["evals", "detail", templateId],
      });
    },
  });
}

export function useSetDefaultVersion(templateId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (versionId) => {
      const { data } = await axios.put(
        endpoints.develop.eval.setDefaultVersion(templateId, versionId),
        {},
      );
      return data?.result;
    },
    onSuccess: (_data, versionId) => {
      queryClient.setQueryData(["evals", "versions", templateId], (prev) => {
        if (
          !Array.isArray(prev?.versions) ||
          !prev.versions.some((v) => v.id === versionId)
        ) {
          return prev;
        }
        return {
          ...prev,
          versions: prev.versions.map((v) => {
            const isDefault = v.id === versionId;
            return { ...v, is_default: isDefault, isDefault };
          }),
        };
      });
      queryClient.invalidateQueries({
        queryKey: ["evals", "versions", templateId],
      });
      queryClient.invalidateQueries({
        queryKey: ["evals", "detail", templateId],
      });
      // A composite's version puts its evaluators back: its own detail (the
      // form refills from it) and the list change too.
      queryClient.invalidateQueries({
        queryKey: ["evals", "composite", templateId],
      });
      queryClient.invalidateQueries({ queryKey: ["evals", "list"] });
    },
  });
}

export function useRestoreVersion(templateId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (versionId) => {
      const { data } = await axios.post(
        endpoints.develop.eval.restoreVersion(templateId, versionId),
        {},
      );
      return data?.result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["evals", "versions", templateId],
      });
      queryClient.invalidateQueries({
        queryKey: ["evals", "detail", templateId],
      });
    },
  });
}
