import { useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { getApiErrorData } from "src/utils/apiError";
import { apiPath } from "src/api/contracts/api-surface";
import { INTERACTIVE_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import {
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsItemNameMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsItemTextMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsMax,
} from "src/generated/api-contracts/api.zod";
import { refreshDrafts, refreshFollowers } from "./versions";
import {
  designNotSaved,
  isDesignEnvId,
} from "src/api/simulate-environments/designDrafts";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

// Observe sessions or calls or dataset rows frozen as evidence for an
// environment's tests, or transcripts a person added, and the review that
// drafts and adds them (simulate/serializers/evidence_import.py).

// The Observe pages' own cap on ticked sources. The create body takes up to
// 2,000 ids (the contract's IdsMax); a filter selection has no such cap.
export const MAX_EVIDENCE_SOURCES = 20;
// The transcript limits of the create body, from the contract.
export const MAX_TRANSCRIPTS =
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsMax;
export const MAX_TRANSCRIPT_CHARS =
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsItemTextMax;
export const TRANSCRIPT_NAME_CHARS =
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsItemNameMax;
// What one import keeps of its sources, in characters (MAX_IMPORT_CHARS).
export const MAX_IMPORT_KEPT_CHARS = 60_000;
// How often drafting progress and open imports are polled while a batch runs.
export const REVIEW_POLL_MS = 10_000;
// Interactive timeout for evidence picker, import list, and review reads.
export const EVIDENCE_REQUEST_TIMEOUT_MS = INTERACTIVE_REQUEST_TIMEOUT_MS;

const importsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/evidence-imports/", {
    id: envId,
  });
const importPath = (envId, importId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/",
    {
      id: envId,
      import_id: importId,
    },
  );
const draftPath = (envId, importId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/draft/",
    { id: envId, import_id: importId },
  );
const addPath = (envId, importId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/add/",
    { id: envId, import_id: importId },
  );

export const evidenceImportKey = (envId, importId) => [
  "harness-evidence-import",
  envId,
  importId,
];
// The environment's imports a person can still finish.
export const evidenceImportsKey = (envId) => [
  "harness-evidence-imports",
  envId,
];
// Which sources (Observe ids, dataset rows) the environment already added or
// drafted: the prefix every such read sits under, refreshed after each write.
export const importedSourcesKey = (envId) => [
  "harness-evidence-imported-sources",
  envId,
];
const refreshImports = (queryClient, envId) => {
  queryClient.invalidateQueries({ queryKey: evidenceImportsKey(envId) });
  queryClient.invalidateQueries({
    queryKey: ["harness-evidence-error-feed", envId],
  });
  queryClient.invalidateQueries({
    queryKey: ["harness-evidence-error-feed-situations", envId],
  });
  queryClient.invalidateQueries({
    queryKey: ["harness-evidence-failing-cases", envId],
  });
  queryClient.invalidateQueries({ queryKey: importedSourcesKey(envId) });
};
// Every import review of the environment: one import's change can move another's
// cases, as a discard or a Reject that makes another import's copy the case to
// draft. A read still under way is dropped first, since it answers from before
// the change.
export const refreshReviews = async (queryClient, envId) => {
  const queryKey = evidenceImportKey(envId).slice(0, 2);
  await queryClient.cancelQueries({ queryKey });
  return queryClient.invalidateQueries({ queryKey });
};

// An Observe import names its project and ids, or the filter selection of
// every source matching it. A dataset import names its dataset, its row ids
// (the rows left out when selectedAllRows) and each column's role; a
// transcript import carries its transcripts ({name, format, text}). Both carry
// whether the person says they come from production: only production evidence
// makes regression tests. Every import says what to draft and where the drafts go.
/** @returns {import("src/generated/api-contracts/api.schemas").EvidenceImportCreateApi} */
export const createBody = ({
  projectId,
  datasetId,
  sourceKind,
  ids,
  selection,
  topic,
  selectedAllRows,
  roles,
  transcripts,
  picks,
  runId,
  scenarioKeys,
  variationsPerCase,
  reproduce,
  production,
  goal,
  startingData,
  suite,
  tags,
}) => {
  const settings = {
    starting_data: startingData,
    suite: suite || undefined,
    tags: tags?.length ? tags : undefined,
  };
  if (sourceKind === "error_feed")
    return {
      source_kind: sourceKind,
      project_id: projectId,
      picks,
      reproduce,
      ...settings,
    };
  if (sourceKind === "failing_case")
    return {
      source_kind: sourceKind,
      run_id: runId,
      scenario_keys: scenarioKeys,
      variations_per_case: variationsPerCase,
      reproduce,
      ...settings,
    };
  if (sourceKind === "transcript")
    return {
      source_kind: sourceKind,
      transcripts,
      production,
      goal,
      ...settings,
    };
  if (sourceKind === "dataset")
    return {
      source_kind: sourceKind,
      dataset_id: datasetId,
      ids,
      selected_all_rows: selectedAllRows,
      columns: { roles },
      production,
      ...settings,
    };
  return {
    project_id: projectId,
    source_kind: sourceKind,
    ...(selection ? { selection } : { ids }),
    // The Insights topic they were picked from, so its page finds the tests.
    ...(topic ? { topic } : {}),
    goal,
    ...settings,
  };
};

/** @returns {Promise<import("src/generated/api-contracts/api.schemas").EvidenceImportApi>} */
export const createEvidenceImport = async (envId, body) => {
  if (isDesignEnvId(envId)) throw designNotSaved();
  return (await axios.post(importsPath(envId), createBody(body))).data;
};

/**
 * @param {string} envId
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").EvidenceImportListItemApi[]>}
 */
export const listEvidenceImports = async (envId, { signal } = {}) =>
  isDesignEnvId(envId)
    ? []
    : (
        await axios.get(importsPath(envId), {
          signal,
          timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
        })
      ).data;

// Nothing of it added: the import goes, and a transcript's stored text with
// it. Some of it added: only the cases not added go.
export const discardEvidenceImport = async (envId, importId) =>
  (await axios.delete(importPath(envId, importId))).data;

// Every waiting case at once (allPending), or the cases named. The reply is
// the light review.
/** @returns {Promise<import("src/generated/api-contracts/api.schemas").EvidenceImportReviewApi>} */
export const draftEvidenceCases = async (
  envId,
  importId,
  { caseIds, shows, allPending },
) =>
  (
    await axios.post(
      draftPath(envId, importId),
      allPending ? { all_pending: true } : { case_ids: caseIds, shows },
    )
  ).data;

/** @returns {Promise<import("src/generated/api-contracts/api.schemas").EvidenceImportAddResponseApi>} */
export const addEvidenceCases = async (
  envId,
  importId,
  { caseIds, expectedDrafts, idempotencyKey },
) =>
  (
    await axios.post(addPath(envId, importId), {
      case_ids: caseIds,
      expected_drafts: expectedDrafts,
      idempotency_key: idempotencyKey,
    })
  ).data;

// The drafts the review saw, as the add expects them: a piece with no open
// draft is `{id: null, revision: 0}`.
export const expectedDraftsOf = (drafts) =>
  Object.fromEntries(
    ["environment", "suite"].map((piece) => [
      piece,
      drafts?.[piece]
        ? { id: drafts[piece].id, revision: drafts[piece].revision ?? 0 }
        : { id: null, revision: 0 },
    ]),
  );

export function useCreateEvidenceImport() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{envId: string} & Record<string, unknown>} */ {
        envId,
        ...body
      },
    ) => createEvidenceImport(envId, body),
    onSuccess: async (data, { envId }) => {
      // A new import can change another's cases, as a retry supersedes an
      // earlier import's blocked case. Ask again for every review first, then
      // set this one, so its own bundle is not read again.
      await refreshReviews(queryClient, envId);
      queryClient.setQueryData(evidenceImportKey(envId, data.id), data);
      refreshImports(queryClient, envId);
    },
  });
}

const staleReviewCodes = new Set([
  "evidence_case_not_pending",
  "evidence_drafting_busy",
  "draft_changed",
]);

const isStaleReview = (error, status) =>
  status === 409 && staleReviewCodes.has(getApiErrorData(error).error);

// The import and its review, which lives under the import's key.
const refreshReview = (client, envId, importId) =>
  client.invalidateQueries({ queryKey: evidenceImportKey(envId, importId) });

// The Draft settings step's second call: every case of a just-created import
// is drafted, 20 at a time, in the background.
export function useDraftAllPending(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {string} */ importId) =>
      draftEvidenceCases(envId, importId, { allPending: true }),
    // The reply is the review's shape, not this import's: read it again. A
    // failed start still leaves the import in Draft imports.
    onSettled: (_data, _error, importId) => {
      refreshReview(queryClient, envId, importId);
      refreshImports(queryClient, envId);
    },
  });
}

// One click keeps its key while the same cases are sent again after a failure
// the server may not have seen; a refusal or other cases mint a new one.
export function useAddEvidenceCases(envId, importId) {
  const queryClient = useQueryClient();
  const pending = useRef(null);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /**
       * @type {{
       *   caseIds: string[],
       *   drafts?: Partial<Record<"environment" | "suite", import("./versions").VersionDraft | null>>,
       * }}
       */
      { caseIds, drafts },
    ) => {
      const expectedDrafts = expectedDraftsOf(drafts);
      const signature = JSON.stringify({ caseIds, expectedDrafts });
      if (pending.current?.signature !== signature) {
        pending.current = { signature, key: harnessIdempotencyKey() };
      }
      return addEvidenceCases(envId, importId, {
        caseIds,
        expectedDrafts,
        idempotencyKey: pending.current.key,
      });
    },
    onSuccess: (data) => {
      pending.current = null;
      queryClient.setQueryData(
        evidenceImportKey(envId, importId),
        data.evidence_import,
      );
      refreshDrafts(queryClient, envId);
      refreshFollowers(queryClient, envId);
      refreshImports(queryClient, envId);
    },
    onError: (error) => {
      const status = error?.statusCode ?? error?.response?.status;
      if (status >= 400 && status < 500) pending.current = null;
      if (error?.error === "draft_changed") refreshDrafts(queryClient, envId);
      if (isStaleReview(error, status))
        return refreshReview(queryClient, envId, importId);
    },
  });
}

// Read from what each import stores, so it is cheap to ask again.
// Poll while any import is still drafting so the Scenarios bar reflects
// completion or blocks without waiting for a tab switch or reload.
export function useEvidenceImports(envId) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId);
  useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.EVIDENCE_IMPORT &&
      event.environment_id === String(envId),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: evidenceImportsKey(envId) });
    },
  });

  return useQuery({
    queryKey: evidenceImportsKey(envId),
    queryFn: ({ signal }) => listEvidenceImports(envId, { signal }),
    enabled: isEnabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    retry: false,
    // With the socket up too: a last batch with nothing left to draft ends the
    // drafting without an event.
    refetchInterval: (query) =>
      Array.isArray(query.state.data) &&
      query.state.data.some((item) => item.status === "drafting")
        ? REVIEW_POLL_MS
        : false,
    meta: { errorHandled: true },
  });
}

export function useDiscardEvidenceImport(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (importId) => discardEvidenceImport(envId, importId),
    onSuccess: (_data, importId) => {
      queryClient.removeQueries({
        queryKey: evidenceImportKey(envId, importId),
      });
      refreshReviews(queryClient, envId);
      refreshImports(queryClient, envId);
    },
  });
}
