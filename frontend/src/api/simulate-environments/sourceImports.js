import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { draftsKey } from "./versions";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

const sourcesPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/sources/", { id: envId });
const capabilitiesPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/sources/capabilities/", {
    id: envId,
  });
const preparePath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/sources/imports/prepare/", {
    id: envId,
  });
const uploadPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/sources/uploads/prepare/", {
    id: envId,
  });
const acceptPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/sources/imports/accept/", {
    id: envId,
  });

export const sourceSummaryKey = (envId) => ["harness-env-sources", envId];
export const sourceCapabilitiesKey = (envId) => [
  ...sourceSummaryKey(envId),
  "capabilities",
];

export const useEnvironmentSources = (envId) =>
  useQuery({
    queryKey: sourceSummaryKey(envId),
    queryFn: async ({ signal }) =>
      (await axios.get(sourcesPath(envId), { signal })).data,
    enabled: Boolean(envId),
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
  });

export const useSourceCapabilities = (envId) =>
  useQuery({
    queryKey: sourceCapabilitiesKey(envId),
    queryFn: async ({ signal }) =>
      (await axios.get(capabilitiesPath(envId), { signal })).data,
    enabled: Boolean(envId),
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
  });

export const sourceReviewKey = (reviewId) => [
  "harness-source-review",
  reviewId,
];

export function useActiveEnvironmentSourceReview(envId) {
  const queryClient = useQueryClient();
  const storageKey = `harness-environment-source-review:${envId}`;
  const queryKey = ["active-environment-source-review", envId];
  const { data: reviewId } = useQuery({
    queryKey,
    queryFn: () => (envId ? sessionStorage.getItem(storageKey) : null),
    enabled: false,
    initialData: () => (envId ? sessionStorage.getItem(storageKey) : null),
  });
  const setReviewId = (id) => {
    if (id) sessionStorage.setItem(storageKey, id);
    else sessionStorage.removeItem(storageKey);
    queryClient.setQueryData(queryKey, id);
  };
  return { reviewId, setReviewId };
}

const reviewInProgress = (review) =>
  ["reading", "accepting"].includes(review?.state);

// `isActive(review)` says whether to keep polling; a refresh review also waits
// for its finish step after it is accepted.
export function useEnvironmentSourceReview(
  reviewId,
  { isActive = reviewInProgress } = {},
) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(reviewId);
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.SOURCE_REVIEW &&
      event.review_id === String(reviewId),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: sourceReviewKey(reviewId) });
    },
  });

  return useQuery({
    queryKey: sourceReviewKey(reviewId),
    queryFn: async ({ signal }) =>
      (
        await axios.get(
          apiPath("/simulate/api/harness-source-reviews/{id}/", {
            id: reviewId,
          }),
          { signal },
        )
      ).data,
    enabled: isEnabled,
    retryOnMount: false,
    refetchOnMount: (query) => (query.state.status === "error" ? false : "always"),
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const active = isActive(query.state.data);
      // With the socket up too: the server gives back a review whose worker was
      // lost only when it is read.
      if (connected && active) return MIN_FALLBACK_POLL_MS;
      return fallbackRefetchInterval(query, {
        active,
        baseMs: MIN_FALLBACK_POLL_MS,
        signature: `${query.state.data?.state ?? ""}|${query.state.data?.updated_at ?? ""}`,
      });
    },
  });
}

export const sourceGenerationPending = (generation) =>
  ["queued", "running"].includes(generation?.state);

export function useEnvironmentSourceGeneration(reviewId, initial) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(reviewId && initial);
  const queryKey = [...sourceReviewKey(reviewId), "generation"];
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.SOURCE_GENERATION &&
      event.review_id === String(reviewId),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey });
    },
  });

  return useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (
        await axios.get(
          apiPath(
            "/simulate/api/harness-source-reviews/{id}/scenario-generation/",
            {
              id: reviewId,
            },
          ),
          { signal },
        )
      ).data,
    enabled: isEnabled,
    initialData: initial,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: sourceGenerationPending(query.state.data),
        baseMs: MIN_FALLBACK_POLL_MS,
        signature: `${query.state.data?.state ?? ""}|${query.state.data?.generated_count ?? ""}`,
      }),
  });
}

function useSourceReviewMutation(path, afterSuccess) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({ reviewId, ...body }) =>
      (await axios.post(path(reviewId), body)).data,
    onSuccess: async (review, request) => {
      const queryKey = sourceReviewKey(review.id);
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData(queryKey, review);
      afterSuccess?.(review, request);
    },
    onError: (error, { reviewId }) => {
      if (reviewId && error?.statusCode === 409) {
        queryClient.invalidateQueries({ queryKey: sourceReviewKey(reviewId) });
      }
    },
  });
}

export const useCreateSourceReview = () =>
  useSourceReviewMutation(() =>
    apiPath("/simulate/api/harness-source-reviews/"),
  );

export const useReprepareEnvironmentSourceReview = () =>
  useSourceReviewMutation((id) =>
    apiPath("/simulate/api/harness-source-reviews/{id}/reprepare/", { id }),
  );

export const useAcceptSourceReview = (afterSuccess) =>
  useSourceReviewMutation(
    (id) =>
      apiPath("/simulate/api/harness-source-reviews/{id}/accept/", { id }),
    afterSuccess,
  );

export const useCancelSourceReview = (afterSuccess) =>
  useSourceReviewMutation(
    (id) =>
      apiPath("/simulate/api/harness-source-reviews/{id}/cancel/", { id }),
    afterSuccess,
  );

export const usePrepareKbSource = (envId) =>
  useMutation({
    mutationFn: async (body) =>
      (await axios.post(preparePath(envId), body)).data,
  });

export const usePrepareUploadSource = (envId) =>
  useMutation({
    mutationFn: async ({ files, purpose, versionId, draft }) => {
      const body = new FormData();
      files.forEach((file) => body.append("files", file));
      body.append("expected_environment_version_id", versionId);
      body.append("expected_draft_revision", String(draft?.revision ?? 0));
      if (draft?.id) body.append("expected_draft_id", draft.id);
      if (purpose) body.append("purpose", purpose);
      return (await axios.post(uploadPath(envId), body)).data;
    },
  });

export const useAcceptSource = (envId) => {
  const queryClient = useQueryClient();
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: sourceSummaryKey(envId) });
    queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
  };
  return useMutation({
    mutationFn: async (body) =>
      (await axios.post(acceptPath(envId), body)).data,
    onSuccess: refresh,
    onError: (error) => {
      if (error?.statusCode === 409) refresh();
    },
  });
};

export const sourceChangesKey = (envId, sourceId) => [
  ...sourceSummaryKey(envId),
  "changes",
  sourceId,
];

// What changed in a source's Knowledge base file since its copy, and the
// scenarios that cite a part no longer in it.
export const useSourceChanges = (envId, sourceId) =>
  useQuery({
    queryKey: sourceChangesKey(envId, sourceId),
    queryFn: async ({ signal }) =>
      (
        await axios.get(
          apiPath(
            "/simulate/api/harness-environments/{id}/sources/{source_id}/changes/",
            { id: envId, source_id: sourceId },
          ),
          { signal },
        )
      ).data,
    enabled: Boolean(envId && sourceId),
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });

// ({ sourceId, accepted, basis }) → { review_id, state }.
export const useAcceptSourceChanges = (envId) => {
  const queryClient = useQueryClient();
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: sourceSummaryKey(envId) });
    queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
  };
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({ sourceId, accepted, basis }) =>
      (
        await axios.post(
          apiPath(
            "/simulate/api/harness-environments/{id}/sources/{source_id}/changes/accept/",
            { id: envId, source_id: sourceId },
          ),
          { accepted, ...basis },
        )
      ).data,
    onError: (error) => {
      if (error?.statusCode === 409) refresh();
    },
  });
};

export function useRetrySourceGeneration(reviewId, envId) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async () =>
      (
        await axios.post(
          apiPath(
            "/simulate/api/harness-source-reviews/{id}/scenario-generation/",
            { id: reviewId },
          ),
          {},
        )
      ).data,
    onSuccess: (data) => {
      client.setQueryData([...sourceReviewKey(reviewId), "generation"], data);
      client.invalidateQueries({ queryKey: sourceSummaryKey(envId) });
    },
    meta: { errorHandled: true },
  });
}
