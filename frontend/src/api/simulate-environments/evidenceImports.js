import { useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import {
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsItemNameMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsItemTextMax,
  simulateApiHarnessEnvironmentsEvidenceImportsBodyTranscriptsMax,
} from "src/generated/api-contracts/api.zod";
import { refreshDrafts, refreshFollowers } from "./versions";
import { designNotSaved, isDesignEnvId } from "./designEnvironment";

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
// How often the review asks again while the builder drafts.
const DRAFTING_POLL_MS = 10_000;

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
const refreshImports = (queryClient, envId) =>
  queryClient.invalidateQueries({ queryKey: evidenceImportsKey(envId) });
// Every import review of the environment: one import's change can move another's
// cases, as a discard that makes another import's repeat the case to draft. A read
// still under way is dropped first, since it answers from before the change.
const refreshReviews = async (queryClient, envId) => {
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
  selectedAllRows,
  roles,
  transcripts,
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
    goal,
    ...settings,
  };
};

/** @returns {Promise<import("src/generated/api-contracts/api.schemas").EvidenceImportApi>} */
export const createEvidenceImport = async (envId, body) => {
  if (isDesignEnvId(envId)) throw designNotSaved();
  return (await axios.post(importsPath(envId), createBody(body))).data;
};

/** @returns {Promise<import("src/generated/api-contracts/api.schemas").EvidenceImportApi>} */
export const getEvidenceImport = async (envId, importId) =>
  (await axios.get(importPath(envId, importId))).data;

/** @returns {Promise<import("src/generated/api-contracts/api.schemas").EvidenceImportListItemApi[]>} */
export const listEvidenceImports = async (envId) =>
  isDesignEnvId(envId) ? [] : (await axios.get(importsPath(envId))).data;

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

export const isEvidenceCaseWaiting = (one) => one?.status === "pending";
export const isEvidenceCaseDrafted = (one) => one?.status === "drafted";

// Read once, and again only while the builder drafts: the bundle re-reads
// Observe and runs redaction, so a focus or remount must not ask for it.
export function useEvidenceImport(envId, importId) {
  return useQuery({
    queryKey: evidenceImportKey(envId, importId),
    queryFn: () => getEvidenceImport(envId, importId),
    enabled: Boolean(envId && importId),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchInterval: (query) =>
      query.state.data?.drafting ? DRAFTING_POLL_MS : false,
    retry: false,
    meta: { errorHandled: true },
  });
}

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
  status === 409 &&
  staleReviewCodes.has(error?.error ?? error?.response?.data?.error);

const refreshReview = (client, envId, importId) =>
  client.invalidateQueries({
    queryKey: evidenceImportKey(envId, importId),
    exact: true,
  });

export function useDraftEvidenceCases(envId, importId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (body) => draftEvidenceCases(envId, importId, body),
    onError: (error) => {
      const status = error?.statusCode ?? error?.response?.status;
      if (status >= 400 && status < 500 && !isStaleReview(error, status))
        return;
      // The server may already be drafting. Read the review, not another POST.
      return refreshReview(queryClient, envId, importId);
    },
    // The answer is the light review shape, not this cache's full import: read it again.
    onSuccess: () => {
      refreshReview(queryClient, envId, importId);
      refreshImports(queryClient, envId);
    },
  });
}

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
    mutationFn: ({ caseIds, drafts }) => {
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
export function useEvidenceImports(envId) {
  return useQuery({
    queryKey: evidenceImportsKey(envId),
    queryFn: () => listEvidenceImports(envId),
    enabled: Boolean(envId),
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
