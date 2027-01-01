import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { getApiErrorData, getApiErrorStatus } from "src/utils/apiError";
import { isShowableText } from "src/utils/safeMessage";
import { apiPath } from "src/api/contracts/api-surface";
import type {
  HarnessNamedSuiteApi,
  HarnessNamedSuiteCreateApi,
  HarnessNamedSuiteListResponseApi,
  HarnessNamedSuiteMemberRevisionApi,
  HarnessNamedSuiteUpdateApi,
  HarnessScenarioNamedSuiteRefApi,
} from "src/generated/api-contracts/api.schemas";
import { harnessScenariosListKey } from "./scenariosHooks";

export const NAMED_SUITE_NAME_MAX_LENGTH = 120;

export type NamedSuiteMemberRevision = Omit<
  HarnessNamedSuiteMemberRevisionApi,
  "revision" | "suite_version_id"
> & {
  revision: number | null;
  suite_version_id: string | null;
};

export type NamedSuite = Omit<HarnessNamedSuiteApi, "revs"> & {
  revs: Record<string, NamedSuiteMemberRevision>;
};

export type NamedSuiteRowSummary = HarnessScenarioNamedSuiteRefApi;

export type NamedSuiteListResponse = Omit<
  HarnessNamedSuiteListResponseApi,
  "suites"
> & {
  suites: NamedSuite[];
};
export type CreateNamedSuiteInput = HarnessNamedSuiteCreateApi;
export type UpdateNamedSuiteInput = HarnessNamedSuiteUpdateApi;

export interface UpdateNamedSuiteVariables extends UpdateNamedSuiteInput {
  readonly suiteId: string;
}

export interface DeleteNamedSuiteVariables {
  readonly suiteId: string;
}

function namedSuitesPath(environmentId: string): string {
  if (!environmentId) {
    throw new Error('Missing API path param "environment_id"');
  }
  return apiPath(
    "/simulate/api/harness-environments/{environment_id}/named-suites/",
    { environment_id: environmentId },
  );
}

function namedSuiteDetailPath(environmentId: string, suiteId: string): string {
  if (!environmentId) {
    throw new Error('Missing API path param "environment_id"');
  }
  if (!suiteId) {
    throw new Error('Missing API path param "suite_id"');
  }
  return apiPath(
    "/simulate/api/harness-environments/{environment_id}/named-suites/{suite_id}/",
    { environment_id: environmentId, suite_id: suiteId },
  );
}

export const namedSuitesKey = (environmentId: string) =>
  ["harness-environment", environmentId, "named-suites"] as const;

export function behindLatestKeysOf(suite: NamedSuite): string[] {
  return suite.scenario_keys.filter(
    (scenarioKey) => suite.revs[scenarioKey]?.behind_latest === true,
  );
}

/**
 * Extracts a user-facing server error message (for example an HTTP 409
 * duplicate suite name refusal) from either an AxiosError or the unwrapped
 * custom error rejected by `src/utils/axios`, collapsing 5xx, transport, or
 * non-showable payloads to `fallback`.
 */
export function namedSuiteErrorMessage(
  error: unknown,
  fallback: string,
): string {
  const data = getApiErrorData(error);
  const status = getApiErrorStatus(error);
  if (
    data.transportCode === "ERR_NETWORK" ||
    (status !== null && status >= 500)
  ) {
    return fallback;
  }
  const candidate = [data.message, data.detail].find(
    (value): value is string =>
      typeof value === "string" && value.trim().length > 0,
  );
  const trimmed = candidate?.trim() ?? "";
  if (trimmed && isShowableText(trimmed)) {
    return trimmed;
  }
  return fallback;
}

export async function listNamedSuites(
  environmentId: string,
  { signal }: { signal?: AbortSignal } = {},
): Promise<NamedSuite[]> {
  const response = await axios.get<NamedSuiteListResponse>(
    namedSuitesPath(environmentId),
    { signal },
  );
  return response.data.suites;
}

export async function createNamedSuite(
  environmentId: string,
  payload: CreateNamedSuiteInput,
): Promise<NamedSuite> {
  const response = await axios.post<NamedSuite>(
    namedSuitesPath(environmentId),
    payload,
  );
  return response.data;
}

export async function updateNamedSuite(
  environmentId: string,
  suiteId: string,
  payload: UpdateNamedSuiteInput,
): Promise<NamedSuite> {
  const response = await axios.patch<NamedSuite>(
    namedSuiteDetailPath(environmentId, suiteId),
    payload,
  );
  return response.data;
}

export async function deleteNamedSuite(
  environmentId: string,
  suiteId: string,
): Promise<void> {
  await axios.delete(namedSuiteDetailPath(environmentId, suiteId));
}

export function useNamedSuites(
  environmentId: string | null | undefined,
  options: { enabled?: boolean } = {},
) {
  const { enabled = true } = options;
  return useQuery({
    queryKey: namedSuitesKey(environmentId ?? ""),
    queryFn: ({ signal }) =>
      listNamedSuites(environmentId as string, { signal }),
    enabled: Boolean(environmentId) && enabled,
    staleTime: 30_000,
    retry: false,
    meta: { errorHandled: true },
  });
}

function useRefreshAfterSuiteChange(environmentId: string) {
  const queryClient = useQueryClient();
  return () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: namedSuitesKey(environmentId) }),
      queryClient.invalidateQueries({
        queryKey: harnessScenariosListKey(environmentId),
      }),
    ]);
}

export function useCreateNamedSuite(environmentId: string) {
  const refresh = useRefreshAfterSuiteChange(environmentId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (payload: CreateNamedSuiteInput) =>
      createNamedSuite(environmentId, payload),
    onSettled: () => refresh(),
  });
}

export function useUpdateNamedSuite(environmentId: string) {
  const refresh = useRefreshAfterSuiteChange(environmentId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ suiteId, ...payload }: UpdateNamedSuiteVariables) =>
      updateNamedSuite(environmentId, suiteId, payload),
    onSettled: () => refresh(),
  });
}

export function useDeleteNamedSuite(environmentId: string) {
  const refresh = useRefreshAfterSuiteChange(environmentId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ suiteId }: DeleteNamedSuiteVariables) =>
      deleteNamedSuite(environmentId, suiteId),
    onSettled: () => refresh(),
  });
}
