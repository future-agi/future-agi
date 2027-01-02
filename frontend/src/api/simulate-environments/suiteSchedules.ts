import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

export type ScheduleCadence = "daily" | "weekly";
export type ScheduleRunStatus =
  | "running"
  | "completed"
  | "failed"
  | "cancelled"
  | "skipped";

export interface SuiteScheduleRun {
  id: string;
  slot_at: string;
  run_id: string | null;
  test_execution_id: string | null;
  status: ScheduleRunStatus;
  pass_rate: number | null;
  previous_pass_rate: number | null;
  regression: boolean;
  skip_code: string;
  skip_reason: string;
  finished_at: string | null;
  created_at: string;
}

export interface SuiteSchedule {
  id: string;
  environment_id: string;
  named_suite_id: string;
  named_suite_name: string;
  environment_version_id: string | null;
  environment_version_number: number | null;
  cadence: ScheduleCadence;
  hour_utc: number;
  weekday: number | null;
  trials: number;
  paused: boolean;
  regression_threshold_pts: number;
  next_run_at: string | null;
  last_run: SuiteScheduleRun | null;
  created_by_email: string | null;
  created_at: string;
  updated_at: string;
}

export interface CreateSuiteScheduleInput {
  named_suite_id: string;
  cadence: ScheduleCadence;
  hour_utc: number;
  weekday?: number | null;
  environment_version_id?: string | null;
  trials?: number;
  regression_threshold_pts?: number;
}

export type UpdateSuiteScheduleInput = Partial<CreateSuiteScheduleInput> & {
  paused?: boolean;
};

export interface SuiteScheduleHistory {
  schedule: SuiteSchedule;
  runs: SuiteScheduleRun[];
}

export function suiteSchedulesPath(environmentId: string): string {
  return apiPath(
    "/simulate/api/harness-environments/{environment_id}/suite-schedules/",
    { environment_id: environmentId },
  );
}

type ScheduleAction = "" | "history/" | "pause/" | "resume/";

function schedulePath(
  environmentId: string,
  scheduleId: string,
  action: ScheduleAction = "",
): string {
  const params = { environment_id: environmentId, schedule_id: scheduleId };
  switch (action) {
    case "history/":
      return apiPath(
        "/simulate/api/harness-environments/{environment_id}/suite-schedules/{schedule_id}/history/",
        params,
      );
    case "pause/":
      return apiPath(
        "/simulate/api/harness-environments/{environment_id}/suite-schedules/{schedule_id}/pause/",
        params,
      );
    case "resume/":
      return apiPath(
        "/simulate/api/harness-environments/{environment_id}/suite-schedules/{schedule_id}/resume/",
        params,
      );
    default:
      return apiPath(
        "/simulate/api/harness-environments/{environment_id}/suite-schedules/{schedule_id}/",
        params,
      );
  }
}

export const suiteSchedulesKey = (environmentId: string) =>
  ["harness-environment", environmentId, "suite-schedules"] as const;

export const suiteScheduleHistoryKey = (
  environmentId: string,
  scheduleId: string,
) => [...suiteSchedulesKey(environmentId), scheduleId, "history"] as const;

export async function listSuiteSchedules(
  environmentId: string,
  { signal }: { signal?: AbortSignal } = {},
): Promise<SuiteSchedule[]> {
  const response = await axios.get<{ schedules: SuiteSchedule[] }>(
    suiteSchedulesPath(environmentId),
    { signal },
  );
  return response.data.schedules;
}

export async function getSuiteScheduleHistory(
  environmentId: string,
  scheduleId: string,
  { signal }: { signal?: AbortSignal } = {},
): Promise<SuiteScheduleHistory> {
  const response = await axios.get<SuiteScheduleHistory>(
    schedulePath(environmentId, scheduleId, "history/"),
    { signal },
  );
  return response.data;
}

export function useSuiteSchedules(
  environmentId: string | null | undefined,
  options: { enabled?: boolean } = {},
) {
  const { enabled = true } = options;
  return useQuery({
    queryKey: suiteSchedulesKey(environmentId ?? ""),
    queryFn: ({ signal }) =>
      listSuiteSchedules(environmentId as string, { signal }),
    enabled: Boolean(environmentId) && enabled,
    staleTime: 30_000,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useSuiteScheduleHistory(
  environmentId: string,
  scheduleId: string | null,
) {
  return useQuery({
    queryKey: suiteScheduleHistoryKey(environmentId, scheduleId ?? ""),
    queryFn: ({ signal }) =>
      getSuiteScheduleHistory(environmentId, scheduleId as string, { signal }),
    enabled: Boolean(environmentId && scheduleId),
    retry: false,
    meta: { errorHandled: true },
  });
}

function useRefresh(environmentId: string) {
  const queryClient = useQueryClient();
  return () =>
    queryClient.invalidateQueries({
      queryKey: suiteSchedulesKey(environmentId),
    });
}

export function useCreateSuiteSchedule(environmentId: string) {
  const refresh = useRefresh(environmentId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (payload: CreateSuiteScheduleInput) =>
      (
        await axios.post<SuiteSchedule>(
          suiteSchedulesPath(environmentId),
          payload,
        )
      ).data,
    onSettled: () => refresh(),
  });
}

export function useUpdateSuiteSchedule(environmentId: string) {
  const refresh = useRefresh(environmentId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({
      scheduleId,
      ...payload
    }: UpdateSuiteScheduleInput & { scheduleId: string }) =>
      (
        await axios.patch<SuiteSchedule>(
          schedulePath(environmentId, scheduleId),
          payload,
        )
      ).data,
    onSettled: () => refresh(),
  });
}

export function useSetSuiteSchedulePaused(environmentId: string) {
  const refresh = useRefresh(environmentId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({
      scheduleId,
      paused,
    }: {
      scheduleId: string;
      paused: boolean;
    }) =>
      (
        await axios.post<SuiteSchedule>(
          schedulePath(
            environmentId,
            scheduleId,
            paused ? "pause/" : "resume/",
          ),
        )
      ).data,
    onSettled: () => refresh(),
  });
}

export function useDeleteSuiteSchedule(environmentId: string) {
  const refresh = useRefresh(environmentId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({ scheduleId }: { scheduleId: string }) => {
      await axios.delete(schedulePath(environmentId, scheduleId));
    },
    onSettled: () => refresh(),
  });
}
