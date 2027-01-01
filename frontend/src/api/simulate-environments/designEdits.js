import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import { harnessEnvironmentKey } from "./environment";
import { refreshEnvironmentViews } from "./environmentViews";

const editsRoot = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-edits/", {
    id: envId,
  });
const addPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-edits/edits/", {
    id: envId,
  });
const undoPath = (envId, editId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/design-edits/edits/{edit_id}/",
    { id: envId, edit_id: editId },
  );
const impactPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-edits/impact/", {
    id: envId,
  });
const approvePath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/design-edits/approve/", {
    id: envId,
  });

export const designEditsKey = (envId, questionId) => [
  "design-edits",
  envId,
  questionId,
];

const CLOSED_CODES = new Set(["design_review_closed"]);

export const isDesignEditsClosed = (error) =>
  error?.statusCode === 409 && CLOSED_CODES.has(error?.error);

export const getDesignEdits = async (envId, { signal } = {}) =>
  (await axios.get(editsRoot(envId), { signal })).data;

export const getDesignEditImpact = async (envId, section, index) =>
  (await axios.get(impactPath(envId), { params: { section, index } })).data;

export function useDesignEdits(envId, questionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: designEditsKey(envId, questionId),
    queryFn: ({ signal }) => getDesignEdits(envId, { signal }),
    enabled: Boolean(envId && questionId) && enabled,
  });
}

function useEditsMutation(envId, questionId, mutationFn) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn,
    onError: (error) => {
      if (error?.statusCode !== 409) return;
      queryClient.invalidateQueries({ queryKey: ["design-edits", envId] });
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
    },
    onSuccess: (edits) => {
      queryClient.setQueryData(designEditsKey(envId, questionId), edits);
    },
  });
}

export const useAddDesignEditLine = (envId, questionId) =>
  useEditsMutation(
    envId,
    questionId,
    async (edit) => (await axios.post(addPath(envId), edit)).data,
  );

export const useUndoDesignEditLine = (envId, questionId) =>
  useEditsMutation(
    envId,
    questionId,
    async (editId) => (await axios.delete(undoPath(envId, editId))).data,
  );

export function useApproveDesignWithEdits(envId, questionId) {
  const queryClient = useQueryClient();
  const mutation = useEditsMutation(envId, questionId, async (revision) => {
    const edits = (await axios.post(approvePath(envId), { revision })).data;
    queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
    queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(envId) });
    refreshEnvironmentViews(queryClient);
    return edits;
  });
  return mutation;
}
