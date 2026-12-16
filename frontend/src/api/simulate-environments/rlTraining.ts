import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import axiosInstance from "src/utils/axios";

export interface RlUiLockRef {
  id: string;
  label: string;
  locked_at: string;
  unlocked_at: string | null;
}

export interface RlUiPerHarnessStats {
  graded: number;
  passed: number;
  failed: number;
  ungraded: number;
  pass_rate: number | null;
  pass_rate_wilson_95: [number, number] | null;
  mean_tool_calls: number | null;
}

export interface RlUiHeldOutSummary {
  evaluation_id: string;
  lock: string | null;
  state: string;
  checkpoint: string;
  pass_rate: number | null;
  ci95: [number, number] | null;
  coverage_too_low: boolean;
  harnesses?: string[];
  per_harness?: Record<string, RlUiPerHarnessStats> | null;
}

export interface RlUiRunRow {
  run_ref: string;
  kind: string;
  trains: "model" | "agent" | string;
  name: string;
  state: string;
  lock: RlUiLockRef | null;
  rounds: number;
  last_checkpoint: string | null;
  attempts: number;
  scored: number;
  passed: number;
  not_scored: number;
  training_pass_rate: number | null;
  trend: number[];
  credits: string | null;
  credits_partial: boolean;
  held_out: RlUiHeldOutSummary | null;
  started_at: string;
  ended_at: string | null;
}

export interface RlUiRunListResponse {
  count: number;
  named_count: number;
  page: number;
  page_size: number;
  results: RlUiRunRow[];
}

export interface RlUiByRoundRow {
  round: number | null;
  date: string | null;
  attempts: number;
  scored: number;
  passed: number;
  pass_rate: number | null;
  checkpoint: string | null;
}

export interface RlUiRunTiles {
  training_pass_rate: number | null;
  attempts: number;
  not_scored: number;
  credits: string | null;
  credits_partial: boolean;
}

export interface RlUiRunHeldOutItem {
  evaluation_id: string;
  lock: string | null;
  checkpoint: string;
  state: string;
  pass_rate: number | null;
  ci95: [number, number] | null;
  coverage_too_low: boolean;
  harnesses?: string[];
  per_harness?: Record<string, RlUiPerHarnessStats> | null;
}

export interface RlUiRunDetailResponse {
  run_ref: string;
  kind: string;
  trains: "model" | "agent" | string;
  name: string;
  state: string;
  lock: RlUiLockRef | null;
  tiles: RlUiRunTiles;
  by_round: RlUiByRoundRow[];
  held_out: RlUiRunHeldOutItem[];
}

export interface RlUiHeldOutItem {
  evaluation_id: string;
  lock: string | null;
  checkpoint: string;
  trains: "model" | "agent" | string;
  run_ref: string | null;
  state: string;
  auto_started: boolean;
  total: number;
  graded: number;
  running: number;
  waiting: number;
  ungraded: number;
  eta_seconds: number | null;
  pass_rate: number | null;
  ci95: [number, number] | null;
  coverage_too_low: boolean;
  harnesses?: string[];
  per_harness?: Record<string, RlUiPerHarnessStats> | null;
  mean_reward?: number | null;
  started_at: string;
  ended_at: string | null;
}

export interface RlUiHeldOutListResponse {
  count: number;
  page: number;
  page_size: number;
  results: RlUiHeldOutItem[];
}

export interface RlUiHeldOutStartPayload {
  checkpoint: string;
  trains: "model" | "agent";
  trials?: number;
  run_ref?: string | null;
  policy: {
    base_url: string;
    api_key: string;
    model?: string;
  };
  agent_prompt?: string;
}

export interface RlUiCompareHeldOut {
  checkpoint: string;
  pass_rate: number | null;
  ci95: [number, number] | null;
}

export interface RlUiCompareRun {
  run_ref: string;
  name: string;
  held_out: RlUiCompareHeldOut | null;
  training_pass_rate: number | null;
}

export interface RlUiCompareHeadline {
  basis: string;
  baseline: string;
  delta: number | null;
  verdict: string;
  training: {
    delta: number | null;
    verdict: string;
  };
}

export interface RlUiCompareCounts {
  better: number;
  worse: number;
  same: number;
  too_few: number;
}

export interface RlUiCompareResponse {
  runs: RlUiCompareRun[];
  headline: RlUiCompareHeadline;
  counts: RlUiCompareCounts;
  scenarios: Array<{
    scenario: string;
    title: string;
    by_run: Array<{
      run_ref: string;
      pass_rate: number | null;
      scored: number;
    }>;
  }>;
}

export interface RlUiAttemptRow {
  attempt_ref: string;
  kind: string;
  number: number;
  round: number | null;
  checkpoint: string | null;
  scenario: string;
  title: string;
  result: string;
  reward: number | null;
  status: string;
  not_scored_reason: string | null;
  steps: number;
  credits: string | null;
  opened_at: string | null;
  finished_at: string | null;
  harness?: string | null;
}

export interface RlUiAttemptListResponse {
  count: number;
  page: number;
  page_size: number;
  results: RlUiAttemptRow[];
}

export async function getRlTrainingRuns(
  environmentId: string,
  params?: { page?: number; page_size?: number; lock?: string },
): Promise<RlUiRunListResponse> {
  const { data } = await axiosInstance.get<RlUiRunListResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/runs/", {
      environment_id: environmentId,
    }),
    { params },
  );
  return data;
}

export async function getRlTrainingRunDetail(
  environmentId: string,
  runRef: string,
): Promise<RlUiRunDetailResponse> {
  const { data } = await axiosInstance.get<RlUiRunDetailResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/runs/{run_ref}/", {
      environment_id: environmentId,
      run_ref: runRef,
    }),
  );
  return data;
}

export async function getRlHeldOutEvaluations(
  environmentId: string,
  params?: { page?: number; page_size?: number; run?: string },
): Promise<RlUiHeldOutListResponse> {
  const { data } = await axiosInstance.get<RlUiHeldOutListResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/held-out/", {
      environment_id: environmentId,
    }),
    { params },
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
): Promise<RlUiCompareResponse> {
  const { data } = await axiosInstance.get<RlUiCompareResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/compare/", {
      environment_id: environmentId,
    }),
    { params },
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
): Promise<RlUiAttemptListResponse> {
  const { data } = await axiosInstance.get<RlUiAttemptListResponse>(
    apiPath("/simulate/api/rl-ui/{environment_id}/attempts/", {
      environment_id: environmentId,
    }),
    { params },
  );
  return data;
}

export function useRlTrainingRuns(
  environmentId: string | undefined,
  params?: { page?: number; page_size?: number; lock?: string },
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: ["simulate", "rl-ui", "runs", environmentId, params ?? {}],
    queryFn: () => getRlTrainingRuns(environmentId as string, params),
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
    queryKey: ["simulate", "rl-ui", "run-detail", environmentId, runRef],
    queryFn: () =>
      getRlTrainingRunDetail(environmentId as string, runRef as string),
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
    queryKey: ["simulate", "rl-ui", "held-out", environmentId, params ?? {}],
    queryFn: () => getRlHeldOutEvaluations(environmentId as string, params),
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
        queryKey: ["simulate", "rl-ui", "held-out", environmentId],
      });
      queryClient.invalidateQueries({
        queryKey: ["simulate", "rl-ui", "runs", environmentId],
      });
      queryClient.invalidateQueries({
        queryKey: ["simulate", "rl-ui", "run-detail", environmentId],
      });
    },
  });
}

export function useRlCompare(
  environmentId: string | undefined,
  params: { runs?: string; checkpoints?: string; run?: string },
  options?: { enabled?: boolean },
) {
  const hasSelection = Boolean(params.runs || (params.checkpoints && params.run));
  return useQuery({
    queryKey: ["simulate", "rl-ui", "compare", environmentId, params],
    queryFn: () => getRlCompare(environmentId as string, params),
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
    queryKey: ["simulate", "rl-ui", "attempts", environmentId, params ?? {}],
    queryFn: () => getRlAttempts(environmentId as string, params),
    enabled: Boolean(environmentId) && (options?.enabled ?? true),
    retry: false,
    meta: { errorHandled: true },
  });
}
