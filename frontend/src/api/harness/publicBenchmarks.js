import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { HARNESS_RELEASES_KEY } from "src/api/harness/releases";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";
import { environmentVersionsKey } from "src/api/simulate-environments/versions";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  backedOffPollMs,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";
import {
  ACTIVE_BENCHMARK_JOB_STATUSES,
  benchmarkCatalogEntryFromApi,
  benchmarkImportFromApi,
  benchmarkReleaseFromApi,
  isBenchmarkLockRunning,
  isBenchmarkParityRunning,
  officialBenchmarkScoreFromApi,
  parityFromApi,
  upstreamUpdateFromApi,
} from "./publicBenchmarks.adapters";

// Public benchmarks imported as locked releases with their own graders (T26).

export {
  ACTIVE_BENCHMARK_JOB_STATUSES,
  benchmarkCatalogEntryFromApi,
  benchmarkImportFromApi,
  benchmarkReleaseFromApi,
  isBenchmarkLockRunning,
  isBenchmarkParityRunning,
  officialBenchmarkScoreFromApi,
  parityFromApi,
  upstreamUpdateFromApi,
};

export const PUBLIC_BENCHMARKS_KEY = ["harness-public-benchmarks"];
export const benchmarkImportKey = (importId) => [
  "harness-public-benchmark-import",
  importId,
];

export const listPublicBenchmarks = async () =>
  (await axios.get(apiPath("/simulate/api/harness-benchmarks/"))).data;

export const getBenchmarkImport = async (importId) =>
  benchmarkImportFromApi(
    (
      await axios.get(
        apiPath("/simulate/api/harness-benchmarks/imports/{import_id}/", {
          import_id: importId,
        }),
      )
    ).data,
  );

export const createBenchmarkImport = async (payload) =>
  benchmarkImportFromApi(
    (
      await axios.post(
        apiPath("/simulate/api/harness-benchmarks/imports/"),
        payload,
      )
    ).data,
  );

export const runBenchmarkParityCheck = async (importId) =>
  benchmarkImportFromApi(
    (
      await axios.post(
        apiPath(
          "/simulate/api/harness-benchmarks/imports/{import_id}/parity-check/",
          {
            import_id: importId,
          },
        ),
        {},
      )
    ).data,
  );

export const applyBenchmarkParityFix = async (importId, payload) =>
  benchmarkImportFromApi(
    (
      await axios.post(
        apiPath(
          "/simulate/api/harness-benchmarks/imports/{import_id}/parity-fix/",
          {
            import_id: importId,
          },
        ),
        payload,
      )
    ).data,
  );

export const lockBenchmarkImport = async (importId, payload = {}) =>
  benchmarkImportFromApi(
    (
      await axios.post(
        apiPath("/simulate/api/harness-benchmarks/imports/{import_id}/lock/", {
          import_id: importId,
        }),
        payload,
      )
    ).data,
  );

export function usePublicBenchmarks({ enabled = true } = {}) {
  return useQuery({
    queryKey: PUBLIC_BENCHMARKS_KEY,
    queryFn: listPublicBenchmarks,
    select: (data) =>
      Array.isArray(data?.results)
        ? data.results.map(benchmarkCatalogEntryFromApi).filter(Boolean)
        : [],
    enabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });
}

export function benchmarkPollIntervalMs(pollCount) {
  return backedOffPollMs(MIN_FALLBACK_POLL_MS, Math.max(0, pollCount - 1));
}

export function useBenchmarkImport(
  importId,
  { enabled = true, polling = false } = {},
) {
  const queryClient = useQueryClient();
  const isEnabled = enabled && Boolean(importId);
  const queryKey = benchmarkImportKey(importId);
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled && polling,
    matches: (event) => {
      if (event.resource === ENVIRONMENT_UPDATE_RESOURCE.BENCHMARK_IMPORT) {
        return event.import_id === String(importId);
      }
      if (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB) {
        const cached = queryClient.getQueryData(queryKey);
        const targetIds = [
          cached?.jobId,
          cached?.parityJobId,
          cached?.lockJobId,
          cached?.environmentId,
        ].filter(Boolean);
        return targetIds.some(
          (id) =>
            event.job_id === String(id) || event.environment_id === String(id),
        );
      }
      return false;
    },
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey });
    },
  });

  return useQuery({
    queryKey,
    queryFn: () => getBenchmarkImport(importId),
    enabled: isEnabled,
    retry: false,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: polling && query.state.status !== "error",
        baseMs: MIN_FALLBACK_POLL_MS,
      }),
    meta: { errorHandled: true },
  });
}

export function invalidateBenchmarkLockQueries(
  queryClient,
  detail,
  supersedesEnvironmentId = null,
) {
  queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
  queryClient.invalidateQueries({ queryKey: HARNESS_RELEASES_KEY });
  queryClient.invalidateQueries({ queryKey: PUBLIC_BENCHMARKS_KEY });
  const supersededId =
    detail?.supersedesEnvironmentId || supersedesEnvironmentId;
  if (supersededId) {
    queryClient.invalidateQueries({
      queryKey: harnessEnvironmentKey(supersededId),
    });
    queryClient.invalidateQueries({
      queryKey: environmentVersionsKey(supersededId),
    });
  }
}

export function useCreateBenchmarkImport() {
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: createBenchmarkImport,
  });
}

export function useRunBenchmarkParityCheck() {
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (id) => runBenchmarkParityCheck(id),
  });
}

export function useApplyBenchmarkParityFix() {
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ id, action }) => applyBenchmarkParityFix(id, { action }),
  });
}

export function useLockBenchmarkImport() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ id, name }) => lockBenchmarkImport(id, name ? { name } : {}),
    onSuccess: (detail, variables) => {
      if (detail?.status === "locked") {
        invalidateBenchmarkLockQueries(
          queryClient,
          detail,
          variables?.supersedesEnvironmentId,
        );
      }
    },
  });
}
