// GS-06 (options-truth L3 G10): a dataset's columns for the dataset list —
// the same request and cache entry as develop-detail's useGetDatasetColumns,
// without importing that module (it pulls the Data tab's cell renderers,
// markdown and code highlighting into the list page).
import { useSyncExternalStore } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

/** `["get-dataset-columns", id, {}]`: useGetDatasetColumns(id)'s key. */
export const datasetColumnsKey = (datasetId) => [
  "get-dataset-columns",
  datasetId,
  {},
];

// Datasets currently pending deletion or already deleted in this session:
// suppress background/mount column reads so deleted rows never spam HTTP 400s.
const deletingIds = new Set();
const listeners = new Set();
const emit = () => listeners.forEach((fn) => fn());
const subscribe = (fn) => {
  listeners.add(fn);
  return () => listeners.delete(fn);
};

export function markDatasetsDeleting(ids) {
  let changed = false;
  (ids ?? []).forEach((id) => {
    if (id && !deletingIds.has(id)) {
      deletingIds.add(id);
      changed = true;
    }
  });
  if (changed) emit();
}

export function unmarkDatasetsDeleting(ids) {
  let changed = false;
  (ids ?? []).forEach((id) => {
    if (deletingIds.delete(id)) changed = true;
  });
  if (changed) emit();
}

export function isDatasetDeleting(datasetId) {
  return Boolean(datasetId && deletingIds.has(datasetId));
}

/** Cancel and evict any in-flight or cached column queries for deleted ids. */
export function cancelDatasetColumnsQueries(queryClient, ids) {
  if (!queryClient) return;
  (ids ?? []).forEach((id) => {
    if (!id) return;
    queryClient.cancelQueries({ queryKey: ["get-dataset-columns", id] });
    queryClient.removeQueries({ queryKey: ["get-dataset-columns", id] });
  });
}

export default function useDatasetColumnsLite(datasetId, options = {}) {
  const queryClient = useQueryClient();
  const suppressed = useSyncExternalStore(
    subscribe,
    () => isDatasetDeleting(datasetId),
    () => false,
  );
  return useQuery({
    queryKey: datasetColumnsKey(datasetId),
    queryFn: ({ signal }) =>
      axios.get(endpoints.develop.getDatasetColumns(datasetId), {
        params: {},
        signal,
      }),
    select: (d) => d.data?.result?.columns,
    staleTime: 60 * 1000,
    retry: (count, err) => {
      const status = err?.statusCode ?? err?.response?.status;
      if (status === 400 || status === 403 || status === 404) return false;
      const defaultRetry = queryClient?.getDefaultOptions?.()?.queries?.retry;
      if (defaultRetry === false) return false;
      if (defaultRetry === true) return true;
      if (typeof defaultRetry === "function") return defaultRetry(count, err);
      if (typeof defaultRetry === "number") return count < defaultRetry;
      return count < 1;
    },
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(datasetId) && !suppressed && options.enabled !== false,
  });
}
