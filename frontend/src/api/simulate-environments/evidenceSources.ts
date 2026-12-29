import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessEnvironmentKey } from "./environment";
import {
  EVIDENCE_REQUEST_TIMEOUT_MS,
  importedSourcesKey,
} from "./evidenceImports";
import type {
  ErrorFeedIssueItemApi,
  ErrorFeedIssuesResponseApi,
  ErrorFeedSituationApi,
  ErrorFeedSituationsResponseApi,
  FailingCaseRowApi,
  FailingCaseRunApi,
  FailingCasesResponseApi,
  HarnessEnvironmentDetailApi,
  ImportedSourcesResponseApi,
} from "src/generated/api-contracts/api.schemas";

export type ErrorFeedIssueItem = ErrorFeedIssueItemApi;
export type ErrorFeedIssuesResponse = ErrorFeedIssuesResponseApi;
export type ErrorFeedSituation = ErrorFeedSituationApi;
export type ErrorFeedSituationsResponse = ErrorFeedSituationsResponseApi;
export type FailingCaseRun = FailingCaseRunApi;
export type FailingCaseRow = FailingCaseRowApi;
export type FailingCasesResponse = FailingCasesResponseApi;
// The answer's bound is declared here until the generated contract carries it:
// at most `limit` ids, with `truncated` when more were left out.
export type ImportedSourcesResponse = ImportedSourcesResponseApi & {
  truncated: boolean;
  limit: number;
};

const errorFeedPath = (envId: string) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-sources/error-feed/",
    { id: envId },
  );

const errorFeedSituationsPath = (envId: string) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-sources/error-feed/situations/",
    { id: envId },
  );

const failingCasesPath = (envId: string) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-sources/failing-cases/",
    { id: envId },
  );

const importedSourcesPath = (envId: string) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-sources/imported/",
    { id: envId },
  );

const workspacePath = (workspaceId: string) =>
  apiPath("/accounts/workspaces/{workspace_id}/", {
    workspace_id: workspaceId,
  });

export const errorFeedSourcesKey = (
  envId: string,
  params: { search?: string; severity?: string; status?: string },
) => ["harness-evidence-error-feed", envId, params];

export function useErrorFeedEvidenceSources(
  envId: string,
  {
    search = "",
    severity = "",
    status = "open",
    limit = 25,
    offset = 0,
    enabled = true,
  }: {
    search?: string;
    severity?: string;
    status?: "open" | "resolved" | "ignored" | "all";
    limit?: number;
    offset?: number;
    enabled?: boolean;
  } = {},
) {
  return useQuery({
    queryKey: errorFeedSourcesKey(envId, { search, severity, status }),
    queryFn: async ({ signal }) =>
      (
        await axios.get<ErrorFeedIssuesResponse>(errorFeedPath(envId), {
          params: {
            search: search || undefined,
            severity: severity || undefined,
            status,
            limit,
            offset,
          },
          signal,
          timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
        })
      ).data,
    enabled: Boolean(enabled && envId),
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useErrorFeedIssueSituations(
  envId: string,
  clusterId: string | null,
  { enabled = true }: { enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: ["harness-evidence-error-feed-situations", envId, clusterId],
    queryFn: async ({ signal }) =>
      (
        await axios.get<ErrorFeedSituationsResponse>(
          errorFeedSituationsPath(envId),
          {
            params: { cluster_id: clusterId },
            signal,
            timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
          },
        )
      ).data,
    enabled: Boolean(enabled && envId && clusterId),
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useFailingCaseEvidenceSources(
  envId: string,
  {
    runId = null,
    limit = 20,
    enabled = true,
  }: { runId?: string | null; limit?: number; enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: ["harness-evidence-failing-cases", envId, runId ?? "latest"],
    queryFn: async ({ signal }) =>
      (
        await axios.get<FailingCasesResponse>(failingCasesPath(envId), {
          params: {
            run_id: runId || undefined,
            limit,
          },
          signal,
          timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
        })
      ).data,
    enabled: Boolean(enabled && envId),
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useImportedEvidenceSources(
  envId: string,
  projectId: string | null,
  ids: string[],
) {
  const keyIds = ids.slice(0, 100).join(",");
  return useQuery({
    queryKey: [...importedSourcesKey(envId), projectId, keyIds],
    queryFn: async ({ signal }) =>
      (
        await axios.get<ImportedSourcesResponseApi>(
          importedSourcesPath(envId),
          {
            params: { project_id: projectId, ids: keyIds },
            signal,
            timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
          },
        )
      ).data,
    enabled: Boolean(envId && projectId && keyIds),
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

// Under the prefix an import or a review write refreshes (importedSourcesKey).
export const importedDatasetRowsKey = (
  envId: string,
  datasetId: string | null,
) => [...importedSourcesKey(envId), "dataset", datasetId];

// The rows of a dataset this environment already added or drafted, by row id:
// at most `limit` of them, with `truncated` when more were left out.
export function useImportedDatasetRows(
  envId: string,
  datasetId: string | null,
) {
  return useQuery({
    queryKey: importedDatasetRowsKey(envId, datasetId),
    queryFn: async ({ signal }) =>
      (
        await axios.get<ImportedSourcesResponse>(importedSourcesPath(envId), {
          params: { dataset_id: datasetId },
          signal,
          timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
        })
      ).data,
    enabled: Boolean(envId && datasetId),
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useUpdateWorkspaceProductionScenarios(envId?: string) {
  const queryClient = useQueryClient();
  const key = harnessEnvironmentKey(envId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({
      workspaceId,
      allowProductionScenarios,
    }: {
      workspaceId: string;
      allowProductionScenarios: boolean;
    }) =>
      (
        await axios.put(workspacePath(workspaceId), {
          allow_production_scenarios: allowProductionScenarios,
        })
      ).data,
    // The switch reads this env's cached detail: flip it now, not when the whole detail refetches.
    onMutate: async ({ allowProductionScenarios }) => {
      await queryClient.cancelQueries({ queryKey: key, exact: true });
      const previous = queryClient.getQueryData(key);
      queryClient.setQueryData<HarnessEnvironmentDetailApi>(key, (detail) =>
        detail
          ? {
              ...detail,
              settings: {
                ...detail.settings,
                allow_production_scenarios: allowProductionScenarios,
              },
            }
          : detail,
      );
      return { previous };
    },
    onError: (_err, _vars, context) => {
      if (context?.previous !== undefined)
        queryClient.setQueryData(key, context.previous);
    },
    // Workspace-wide: every env's detail carries it.
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: ["harness-environment"],
      }),
  });
}
