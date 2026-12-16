// the interface contract (lane w3-rows-in A7): IM1 import jobs and a dataset's saved import
// sources. Shapes: src/_mock/prototype/CONTRACT.md "the interface contract · implementation".
import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { v4 as uuid } from "uuid";
import axios, { endpoints } from "src/utils/axios";
import { datasetSourcesOffered } from "src/sections/common/Collab/routeOffer";

const R2 = () => endpoints.develop.r2;
const terminal = (state) => ["done", "failed", "cancelled"].includes(state);

/** Only the accepted job can confirm completion; dataset totals cannot. */
export async function waitForImportJob(jobId, signal) {
  for (let attempt = 0; attempt < 60; attempt += 1) {
    signal?.throwIfAborted();
    const job = (
      await axios.get(R2().importJob(jobId), { signal, timeout: 10000 })
    ).data?.result;
    if (job?.state === "done") {
      if (!Number.isInteger(job.result?.added) || job.result.added < 0)
        throw new Error("Import result is unavailable. Check import again.");
      return { ...job.result, persisted: true };
    }
    if (terminal(job?.state)) {
      const error = new Error(job.error || "Import did not complete.");
      error.terminal = true;
      throw error;
    }
    if (!["queued", "running"].includes(job?.state))
      throw new Error("Import status is unavailable. Check import again.");
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
  throw new Error("Import is still processing. Check import again.");
}

export const importSourcesKey = (datasetId) => [
  "develop",
  "import-sources",
  datasetId,
];

/**
 * GET imports/jobs/{id}/ → `{job_id, state, done, total, dataset_id,
 * result}`; polls every second while the job runs.
 */
export function useImportJob(jobId) {
  return useQuery({
    queryKey: ["develop", "import-job", jobId],
    queryFn: () =>
      axios.get(R2().importJob(jobId)).then((res) => res.data?.result),
    enabled: Boolean(jobId),
    refetchInterval: (query) =>
      query.state.status === "error" || terminal(query.state.data?.state)
        ? false
        : 1000,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: 0,
  });
}

/**
 * GET a dataset's saved sources (`[]` when none). Not read where this build
 * has no sources route: the chip then shows nothing, as when the read fails.
 */
export function useImportSources(datasetId, options = {}) {
  return useQuery({
    queryKey: importSourcesKey(datasetId),
    queryFn: async ({ signal }) => {
      const sources = [];
      for (let page = 0; ; page += 1) {
        const result = (
          await axios.get(R2().importSources(datasetId), {
            params: { page, page_size: 100 },
            signal,
          })
        ).data?.result;
        const batch = result?.sources ?? [];
        sources.push(...batch);
        if (
          !batch.length ||
          !Number.isInteger(result?.total) ||
          sources.length >= result.total
        )
          return sources;
      }
    },
    staleTime: 15 * 1000,
    ...options,
    enabled: (options.enabled ?? Boolean(datasetId)) && datasetSourcesOffered(),
  });
}

function useSourcesMutation(datasetId, mutationFn) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn,
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: importSourcesKey(datasetId) }),
  });
}

/** POST `{name, import, window, on_refresh}` → the saved source. */
export const useCreateImportSource = (datasetId) =>
  useSourcesMutation(datasetId, (body) =>
    axios
      .post(R2().importSources(datasetId), body)
      .then((res) => res.data?.result),
  );

/** PATCH `{sourceId, name?, window?, on_refresh?, paused?}`. */
export const useUpdateImportSource = (datasetId) =>
  useSourcesMutation(datasetId, ({ sourceId, ...patch }) =>
    axios
      .patch(R2().importSource(datasetId, sourceId), patch)
      .then((res) => res.data?.result),
  );

/** DELETE one source. */
export const useDeleteImportSource = (datasetId) =>
  useSourcesMutation(datasetId, (sourceId) =>
    axios
      .delete(R2().importSource(datasetId, sourceId))
      .then((res) => res.data?.result),
  );

/** Refresh retries keep their accepted job and idempotency key. */
export function useRefreshImportSource(datasetId) {
  const requests = useRef(new Map());
  const controller = useRef(null);
  useEffect(() => () => controller.current?.abort(), []);
  return useSourcesMutation(datasetId, async (sourceId) => {
    controller.current = new AbortController();
    const signal = controller.current.signal;
    const request = requests.current.get(sourceId) ?? { key: uuid() };
    requests.current.set(sourceId, request);
    try {
      if (!request.jobId) {
        const response = (
          await axios.post(
            R2().importSourceRefresh(datasetId, sourceId),
            { idempotency_key: request.key },
            { signal },
          )
        ).data?.result;
        if (!response?.job_id) return response;
        request.jobId = response.job_id;
      }
      const result = await waitForImportJob(request.jobId, signal);
      requests.current.delete(sourceId);
      return result;
    } catch (error) {
      // A failed job can be re-dispatched by repeating its original key.
      if (error.terminal) request.jobId = null;
      throw error;
    }
  });
}
