import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { HARNESS_RELEASES_KEY } from "src/api/harness/releases";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";
import { environmentVersionsKey } from "src/api/simulate-environments/versions";
import {
  benchmarkCatalogEntryFromApi,
  benchmarkImportFromApi,
  benchmarkReleaseFromApi,
  officialBenchmarkScoreFromApi,
  parityFromApi,
  upstreamUpdateFromApi,
} from "./publicBenchmarks.adapters";

// Public benchmarks imported as locked releases with their own graders (T26).

export {
  benchmarkCatalogEntryFromApi,
  benchmarkImportFromApi,
  benchmarkReleaseFromApi,
  officialBenchmarkScoreFromApi,
  parityFromApi,
  upstreamUpdateFromApi,
};

export const PUBLIC_BENCHMARKS_KEY = ["harness-public-benchmarks"];

export const listPublicBenchmarks = async () =>
  (await axios.get(apiPath("/simulate/api/harness-benchmarks/"))).data;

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
    meta: { errorHandled: true },
  });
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
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      queryClient.invalidateQueries({ queryKey: HARNESS_RELEASES_KEY });
      queryClient.invalidateQueries({ queryKey: PUBLIC_BENCHMARKS_KEY });
      const supersededId =
        detail?.supersedesEnvironmentId || variables?.supersedesEnvironmentId;
      if (supersededId) {
        queryClient.invalidateQueries({
          queryKey: harnessEnvironmentKey(supersededId),
        });
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(supersededId),
        });
      }
    },
  });
}
