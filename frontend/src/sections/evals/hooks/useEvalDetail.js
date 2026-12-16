import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { format } from "date-fns";
import axios, { endpoints } from "src/utils/axios";

export const evalDetailQuery = (templateId) => ({
  queryKey: ["evals", "detail", templateId],
  queryFn: async () => {
    const { data } = await axios.get(
      endpoints.develop.eval.getEvalDetail(templateId),
    );
    return data?.result;
  },
});

/**
 * Hook to fetch a single eval template's detail.
 */
export function useEvalDetail(templateId) {
  return useQuery({
    ...evalDetailQuery(templateId),
    enabled: !!templateId,
  });
}

/**
 * A blank model means none is picked yet (deployments without Turing have no
 * default), and code evals don't use one. The update API rejects a blank
 * model and treats an absent one as "unchanged", so leave it out.
 */
export function toEvalUpdatePayload(payload) {
  if (!payload || (payload.model && payload.eval_type !== "code")) {
    return payload;
  }
  const { model: _model, ...rest } = payload;
  return rest;
}

/**
 * Hook to update an eval template.
 * Callers must explicitly state whether the update is a draft (`{ isDraft }`).
 * Invalidates the detail + list caches on success.
 */
export function useUpdateEval(templateId, options) {
  if (typeof options?.isDraft !== "boolean") {
    throw new TypeError(
      "useUpdateEval requires an explicit boolean isDraft option",
    );
  }
  const { isDraft } = options;
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      if (isDraft && payload?.publish) {
        throw new TypeError("A draft update cannot set publish: true");
      }
      const { data } = await axios.put(
        endpoints.develop.eval.updateEvalTemplate(templateId),
        toEvalUpdatePayload({ ...payload, is_draft: isDraft }),
      );
      return data?.result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["evals", "detail", templateId],
      });
      queryClient.invalidateQueries({ queryKey: ["evals", "list"] });
    },
  });
}

/**
 * Hook to publish an eval template whose id is known only when the mutation
 * runs, such as a draft the save itself created. Sends the same payload as
 * useUpdateEval with { isDraft: false } and invalidates the same caches.
 * Call it as mutateAsync({ templateId, payload }).
 */
export function usePublishEvalById() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ templateId, payload }) => {
      const { data } = await axios.put(
        endpoints.develop.eval.updateEvalTemplate(templateId),
        toEvalUpdatePayload({ ...payload, is_draft: false }),
      );
      return data?.result;
    },
    onSuccess: (_result, { templateId }) => {
      queryClient.invalidateQueries({
        queryKey: ["evals", "detail", templateId],
      });
      queryClient.invalidateQueries({ queryKey: ["evals", "list"] });
    },
  });
}

const COPY_SUFFIX = /(_copy_\d{2}-\d{2}-\d{4}_\d{2}-\d{2}-\d{2})+$/;

// Strip any prior _copy_<timestamp> so duplicating a copy stays flat.
function buildCopyName(sourceName) {
  const baseName = (sourceName || "eval").replace(COPY_SUFFIX, "");
  return `${baseName}_copy_${format(new Date(), "dd-MM-yyyy_HH-mm-ss")}`;
}

/** Hook to duplicate an eval template. */
export function useDuplicateEval(templateId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (sourceName) => {
      const { data } = await axios.post(
        endpoints.develop.eval.duplicateEvalsTemplate,
        {
          eval_template_id: templateId,
          name: buildCopyName(sourceName),
        },
      );
      return data?.result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["evals", "list"] });
    },
  });
}
