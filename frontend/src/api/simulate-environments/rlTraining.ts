import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import { rlTrainingKeys } from "src/api/rl-training/keys";
import type {
  RlUiAttemptListApi,
  RlUiAttemptRowApi,
  RlUiByRoundApi,
  RlUiCompareApi,
  RlUiCompareCountsApi,
  RlUiCompareHeadlineApi,
  RlUiCompareHeldOutApi,
  RlUiCompareRunApi,
  RlUiHeldOutApi,
  RlUiHeldOutListApi,
  RlUiHeldOutStartRequestApi,
  RlUiHeldOutSummaryApi,
  RlUiLockRefApi,
  RlUiRunDetailApi,
  RlUiRunHeldOutItemApi,
  RlUiRunListApi,
  RlUiRunRowApi,
  RlUiRunTilesApi,
} from "src/generated/api-contracts/api.schemas";
import axiosInstance from "src/utils/axios";

export type RlUiLockRef = RlUiLockRefApi;
export type RlUiHeldOutSummary = RlUiHeldOutSummaryApi;
export type RlUiRunRow = RlUiRunRowApi;
export type RlUiRunListResponse = RlUiRunListApi;
export type RlUiByRoundRow = RlUiByRoundApi;
export type RlUiRunTiles = RlUiRunTilesApi;
export type RlUiRunHeldOutItem = RlUiRunHeldOutItemApi;
export type RlUiRunDetailResponse = RlUiRunDetailApi;
export type RlUiHeldOutItem = RlUiHeldOutApi;
export type RlUiHeldOutListResponse = RlUiHeldOutListApi;
export type RlUiHeldOutStartPayload = RlUiHeldOutStartRequestApi;
export type RlUiCompareHeldOut = RlUiCompareHeldOutApi;
export type RlUiCompareRun = RlUiCompareRunApi;
export type RlUiCompareHeadline = RlUiCompareHeadlineApi;
export type RlUiCompareCounts = RlUiCompareCountsApi;
export type RlUiCompareResponse = RlUiCompareApi;
export type RlUiAttemptRow = RlUiAttemptRowApi;
export type RlUiAttemptListResponse = RlUiAttemptListApi;

export interface RlUiPerHarnessStats {
  graded: number;
  passed: number;
  failed: number;
  ungraded: number;
  pass_rate: number | null;
  pass_rate_wilson_95: [number, number] | null;
  mean_tool_calls: number | null;
}

export async function getRlTrainingRuns(
  environmentId: string,
  params?: { page?: number; page_size?: number; lock?: string },
  { signal }: { signal?: AbortSignal } = {},
): Promise<RlUiRunListResponse> {
  const { data } = await axiosInstance.get<RlUiRunListResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/runs/", {
      environment_id: environmentId,
    }),
    { params, signal },
  );
  return data;
}

export async function getRlTrainingRunDetail(
  environmentId: string,
  runRef: string,
  { signal }: { signal?: AbortSignal } = {},
): Promise<RlUiRunDetailResponse> {
  const { data } = await axiosInstance.get<RlUiRunDetailResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/runs/{run_ref}/", {
      environment_id: environmentId,
      run_ref: runRef,
    }),
    { signal },
  );
  return data;
}

export async function getRlHeldOutEvaluations(
  environmentId: string,
  params?: { page?: number; page_size?: number; run?: string },
  { signal }: { signal?: AbortSignal } = {},
): Promise<RlUiHeldOutListResponse> {
  const { data } = await axiosInstance.get<RlUiHeldOutListResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/held-out/", {
      environment_id: environmentId,
    }),
    { params, signal },
  );
  return data;
}

export async function startRlHeldOutEvaluation(
  environmentId: string,
  payload: RlUiHeldOutStartPayload,
): Promise<RlUiHeldOutItem> {
  const { data } = await axiosInstance.post<RlUiHeldOutItem>(
    apiPath("/simulate/api/rl-ui/{environment_id}/held-out/", {
      environment_id: environmentId,
    }),
    payload,
  );
  return data;
}

export async function getRlCompare(
  environmentId: string,
  params: { runs?: string; checkpoints?: string; run?: string },
  { signal }: { signal?: AbortSignal } = {},
): Promise<RlUiCompareResponse> {
  const { data } = await axiosInstance.get<RlUiCompareResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/compare/", {
      environment_id: environmentId,
    }),
    { params, signal },
  );
  return data;
}

export async function getRlAttempts(
  environmentId: string,
  params?: {
    run?: string;
    checkpoint?: string;
    scenario?: string;
    result?: string;
    page?: number;
    page_size?: number;
  },
  { signal }: { signal?: AbortSignal } = {},
): Promise<RlUiAttemptListResponse> {
  const { data } = await axiosInstance.get<RlUiAttemptListResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/attempts/", {
      environment_id: environmentId,
    }),
    { params, signal },
  );
  return data;
}

export function useRlTrainingRuns(
  environmentId: string | undefined,
  params?: { page?: number; page_size?: number; lock?: string },
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: rlTrainingKeys.tabRead(environmentId, "runs", params),
    queryFn: ({ signal }) =>
      getRlTrainingRuns(environmentId as string, params, { signal }),
    enabled: Boolean(environmentId) && (options?.enabled ?? true),
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useRlTrainingRunDetail(
  environmentId: string | undefined,
  runRef: string | undefined,
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: rlTrainingKeys.tabRead(environmentId, "run-detail", { runRef }),
    queryFn: ({ signal }) =>
      getRlTrainingRunDetail(environmentId as string, runRef as string, {
        signal,
      }),
    enabled:
      Boolean(environmentId && runRef) && (options?.enabled ?? true),
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useRlHeldOutEvaluations(
  environmentId: string | undefined,
  params?: { page?: number; page_size?: number; run?: string },
  options?: {
    enabled?: boolean;
    refetchInterval?:
      | number
      | false
      | ((query: {
          state: { data?: RlUiHeldOutListResponse };
        }) => number | false);
  },
) {
  return useQuery({
    queryKey: rlTrainingKeys.tabRead(environmentId, "held-out", params),
    queryFn: ({ signal }) =>
      getRlHeldOutEvaluations(environmentId as string, params, { signal }),
    enabled: Boolean(environmentId) && (options?.enabled ?? true),
    refetchInterval: options?.refetchInterval,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useStartRlHeldOutEvaluation(environmentId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: RlUiHeldOutStartPayload) =>
      startRlHeldOutEvaluation(environmentId as string, payload),
    onSuccess: () => {
      if (!environmentId) return;
      queryClient.invalidateQueries({
        queryKey: rlTrainingKeys.tab(environmentId),
      });
    },
    meta: { errorHandled: true },
  });
}

export function useRlCompare(
  environmentId: string | undefined,
  params: { runs?: string; checkpoints?: string; run?: string },
  options?: { enabled?: boolean },
) {
  const hasSelection = Boolean(params.runs || (params.checkpoints && params.run));
  return useQuery({
    queryKey: rlTrainingKeys.tabRead(environmentId, "compare", params),
    queryFn: ({ signal }) =>
      getRlCompare(environmentId as string, params, { signal }),
    enabled:
      Boolean(environmentId) && hasSelection && (options?.enabled ?? true),
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useRlAttempts(
  environmentId: string | undefined,
  params?: {
    run?: string;
    checkpoint?: string;
    scenario?: string;
    result?: string;
    page?: number;
    page_size?: number;
  },
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: rlTrainingKeys.tabRead(environmentId, "attempts", params),
    queryFn: ({ signal }) =>
      getRlAttempts(environmentId as string, params, { signal }),
    enabled: Boolean(environmentId) && (options?.enabled ?? true),
    retry: false,
    meta: { errorHandled: true },
  });
}
