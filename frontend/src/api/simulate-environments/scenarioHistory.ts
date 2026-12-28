import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import type {
  HarnessHistoryEntryApi,
  HarnessHistoryResponseApi,
  HarnessScenarioActorRefApi,
  HarnessScenarioRecentRunApi,
  HarnessScenarioRunDetailApi,
  HarnessScenarioRunsResponseApi,
  HarnessScenarioTrialOutcomeApi,
} from "src/generated/api-contracts/api.schemas";

export const SCENARIO_HISTORY_KIND = {
  RUN: "run",
  SUITE_VERSION: "suite_version",
  ENVIRONMENT_VERSION: "environment_version",
  EVIDENCE_IMPORT: "evidence_import",
} as const;

export type ScenarioHistoryKind =
  (typeof SCENARIO_HISTORY_KIND)[keyof typeof SCENARIO_HISTORY_KIND];

export const RECENT_RUN_OUTCOME = {
  PASSED: "passed",
  FAILED: "failed",
  FLAKY: "flaky",
  INCONCLUSIVE: "inconclusive",
} as const;

export type RecentRunOutcome =
  (typeof RECENT_RUN_OUTCOME)[keyof typeof RECENT_RUN_OUTCOME];

export const TRIAL_OUTCOME = {
  PASSED: "passed",
  FAILED: "failed",
  ERROR: "error",
  INCONCLUSIVE: "inconclusive",
} as const;

export type TrialOutcome =
  (typeof TRIAL_OUTCOME)[keyof typeof TRIAL_OUTCOME];

export const SCENARIO_HISTORY_DEFAULT_LIMIT = 25;
export const SCENARIO_RUNS_DEFAULT_LIMIT = 10;

export type ScenarioHistoryActor = HarnessScenarioActorRefApi;

export type ScenarioHistoryItem = Omit<
  HarnessHistoryEntryApi,
  | "actor"
  | "origin"
  | "version_label"
  | "status"
  | "scenario_count"
  | "run_id"
  | "test_execution_id"
  | "run_number"
  | "pass_rate"
  | "outcome_status"
> & {
  actor: ScenarioHistoryActor | null;
  origin: string | null;
  version_label: string | null;
  status: string | null;
  scenario_count: number | null;
  run_id: string | null;
  test_execution_id: string | null;
  run_number: number | null;
  pass_rate: number | null;
  outcome_status: string | null;
};

export type ScenarioHistoryResponse = Omit<
  HarnessHistoryResponseApi,
  "results" | "next_before" | "next_before_id"
> & {
  results: ScenarioHistoryItem[];
  next_before: string | null;
  next_before_id?: string | null;
};

export interface ScenarioHistoryCursor {
  before: string;
  before_id?: string | null;
}

export interface ScenarioHistoryQueryParams {
  limit?: number;
  before?: string | null;
  before_id?: string | null;
  kind?: ScenarioHistoryKind | readonly ScenarioHistoryKind[];
}

export type RecentRunSummary = Omit<
  HarnessScenarioRecentRunApi,
  | "run_number"
  | "suite_version_id"
  | "suite_version_label"
  | "agent_version_label"
  | "completed_at"
> & {
  run_number: number | null;
  suite_version_id: string | null;
  suite_version_label: string | null;
  agent_version_label: string | null;
  completed_at: string | null;
};

export type ScenarioRunTrial = Omit<
  HarnessScenarioTrialOutcomeApi,
  "outcome"
> & {
  outcome: TrialOutcome;
};

export type ScenarioRunDetail = Omit<
  HarnessScenarioRunDetailApi,
  | "run_number"
  | "suite_version_id"
  | "suite_version_label"
  | "agent_version_label"
  | "completed_at"
  | "trials"
> & {
  run_number: number | null;
  suite_version_id: string | null;
  suite_version_label: string | null;
  agent_version_label: string | null;
  completed_at: string | null;
  trials: ScenarioRunTrial[];
};

export type ScenarioRunsResponse = Omit<
  HarnessScenarioRunsResponseApi,
  "runs"
> & {
  runs: ScenarioRunDetail[];
};

const scenarioHistoryPath = (environmentId: string): string =>
  apiPath("/simulate/api/harness-environments/{id}/scenarios/history/", {
    id: environmentId,
  });

const scenarioRunsPath = (environmentId: string, scenarioKey: string): string =>
  apiPath("/simulate/api/harness-environments/{id}/scenarios/{key}/runs/", {
    id: environmentId,
    key: scenarioKey,
  });

function serializeQueryParams(params: Record<string, unknown>): string {
  const searchParams = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item !== undefined && item !== null && item !== "") {
          searchParams.append(key, String(item));
        }
      }
    } else {
      searchParams.append(key, String(value));
    }
  }
  return searchParams.toString();
}

export const scenarioHistoryKey = (
  environmentId: string | null | undefined,
  params: ScenarioHistoryQueryParams = {},
) => ["harness-environment", environmentId, "scenarios-history", params] as const;

export const scenarioRunsKey = (
  environmentId: string | null | undefined,
  scenarioKey: string | null | undefined,
  limit = SCENARIO_RUNS_DEFAULT_LIMIT,
) =>
  [
    "harness-environment",
    environmentId,
    "scenario-runs",
    scenarioKey,
    limit,
  ] as const;

export async function fetchScenarioHistory(
  environmentId: string,
  params: ScenarioHistoryQueryParams = {},
  { signal }: { signal?: AbortSignal } = {},
): Promise<ScenarioHistoryResponse> {
  const queryParams: Record<string, unknown> = {};
  if (params.limit !== undefined) queryParams.limit = params.limit;
  if (params.before) queryParams.before = params.before;
  if (params.before_id) queryParams.before_id = params.before_id;
  if (params.kind !== undefined) queryParams.kind = params.kind;

  const response = await axios.get<ScenarioHistoryResponse>(
    scenarioHistoryPath(environmentId),
    {
      params: queryParams,
      paramsSerializer: serializeQueryParams,
      signal,
    },
  );
  return response.data;
}

export function useInfiniteScenarioHistory(
  environmentId: string | null | undefined,
  params: Omit<ScenarioHistoryQueryParams, "before" | "before_id"> = {},
  options: { enabled?: boolean } = {},
) {
  const enabled = Boolean(environmentId) && (options.enabled ?? true);
  return useInfiniteQuery({
    queryKey: [...scenarioHistoryKey(environmentId, params), "infinite"],
    initialPageParam: null as ScenarioHistoryCursor | null,
    queryFn: ({ pageParam, signal }) =>
      fetchScenarioHistory(
        environmentId as string,
        {
          ...params,
          before: pageParam?.before ?? null,
          before_id: pageParam?.before_id ?? null,
        },
        { signal },
      ),
    getNextPageParam: (lastPage): ScenarioHistoryCursor | undefined =>
      lastPage.has_more && lastPage.next_before
        ? {
            before: lastPage.next_before,
            before_id: lastPage.next_before_id ?? null,
          }
        : undefined,
    enabled,
    retry: false,
    meta: { errorHandled: true },
  });
}

export async function fetchScenarioRuns(
  environmentId: string,
  scenarioKey: string,
  limit = SCENARIO_RUNS_DEFAULT_LIMIT,
  { signal }: { signal?: AbortSignal } = {},
): Promise<ScenarioRunsResponse> {
  const response = await axios.get<ScenarioRunsResponse>(
    scenarioRunsPath(environmentId, scenarioKey),
    { params: { limit }, signal },
  );
  return response.data;
}

export function useScenarioRuns(
  environmentId: string | null | undefined,
  scenarioKey: string | null | undefined,
  options: { limit?: number; enabled?: boolean } = {},
) {
  const limit = options.limit ?? SCENARIO_RUNS_DEFAULT_LIMIT;
  const enabled =
    Boolean(environmentId) &&
    Boolean(scenarioKey) &&
    (options.enabled ?? true);
  return useQuery({
    queryKey: scenarioRunsKey(environmentId, scenarioKey, limit),
    queryFn: ({ signal }) =>
      fetchScenarioRuns(environmentId as string, scenarioKey as string, limit, {
        signal,
      }),
    enabled,
    retry: false,
    meta: { errorHandled: true },
  });
}
