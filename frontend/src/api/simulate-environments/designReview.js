import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { myEnvironmentsListKey } from "./environments";
import { harnessEnvironmentKey } from "./environment";

const reviewPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-review/", {
    id: envId,
  });
const editsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-review/edits/", {
    id: envId,
  });
const editPath = (envId, editId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/design-review/edits/{edit_id}/",
    { id: envId, edit_id: editId },
  );
const impactPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-review/impact/", {
    id: envId,
  });
const approvePath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-review/approve/", {
    id: envId,
  });

const discardPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-review/discard/", {
    id: envId,
  });

export const designReviewKey = (envId) => ["design-review", envId];

const CLOSED_CODES = new Set([
  "design_review_closed",
  "design_review_not_waiting",
]);

export const isDesignClosed = (error) =>
  error?.statusCode === 409 && CLOSED_CODES.has(error?.error);

const readAgainOnConflict = (queryClient, envId, error) => {
  if (error?.statusCode !== 409) return;
  queryClient.invalidateQueries({ queryKey: designReviewKey(envId) });
  queryClient.invalidateQueries({ queryKey: ["harness-job", envId] });
  queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(envId) });
};

export const getDesignReview = async (envId) =>
  (await axios.get(reviewPath(envId))).data;

export const getDesignImpact = async (envId, kind, id) =>
  (await axios.get(impactPath(envId), { params: { kind, id } })).data;

export function useDesignReview(envId, { enabled = true } = {}) {
  return useQuery({
    queryKey: designReviewKey(envId),
    queryFn: () => getDesignReview(envId),
    enabled: Boolean(envId) && enabled,
  });
}

function useReviewMutation(envId, mutationFn) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn,
    onError: (error) => readAgainOnConflict(queryClient, envId, error),
    onSuccess: (review) => {
      queryClient.setQueryData(designReviewKey(envId), review);
    },
  });
}

export const useAddDesignEdit = (envId) =>
  useReviewMutation(
    envId,
    async (edit) => (await axios.post(editsPath(envId), edit)).data,
  );

export const useUndoDesignEdit = (envId) =>
  useReviewMutation(
    envId,
    async (editId) => (await axios.delete(editPath(envId, editId))).data,
  );

export function useApproveDesign(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (revision) =>
      (await axios.post(approvePath(envId), { revision })).data,
    onError: (error) => readAgainOnConflict(queryClient, envId, error),
    onSuccess: (review) => {
      queryClient.setQueryData(designReviewKey(envId), review);
      queryClient.invalidateQueries({ queryKey: ["harness-job", envId] });
      queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(envId) });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
    },
  });
}

export function useDiscardDesign(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async () => (await axios.post(discardPath(envId), {})).data,
    onError: (error) => readAgainOnConflict(queryClient, envId, error),
    onSuccess: () => {
      queryClient.removeQueries({ queryKey: designReviewKey(envId) });
      queryClient.removeQueries({ queryKey: harnessEnvironmentKey(envId) });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
    },
  });
}
