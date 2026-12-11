import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

/**
 * Resolve the dataset access route only when registered on `endpoints`.
 * Keeping this lookup dynamic avoids issuing 404 requests on builds where
 * fine-grained dataset access routes are not enabled.
 */
export function resolveDatasetAccessRoute(datasetId) {
  const routeBuilder = endpoints?.develop?.datasetAccess;
  if (typeof routeBuilder === "function" && datasetId) {
    return routeBuilder(datasetId);
  }
  return null;
}

export function useDatasetAccessQuery(datasetId, options = {}) {
  const route = resolveDatasetAccessRoute(datasetId);
  const callerEnabled = options?.enabled ?? true;
  const enabled = Boolean(datasetId && route && callerEnabled);

  return useQuery({
    queryKey: ["dataset-access", datasetId ?? null],
    queryFn: async () => {
      const response = await axios.get(route);
      return response?.data?.result ?? response?.data ?? null;
    },
    retry: false,
    ...options,
    // Keep enabled last so callers cannot bypass the missing-route / missing-id guard.
    enabled,
  });
}
