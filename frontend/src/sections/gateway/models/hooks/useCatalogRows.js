import { useCallback, useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useOrganization } from "src/contexts/OrganizationContext";
import { useProviderHealth } from "../../providers/hooks/useGatewayConfig";

const validProviders = (data) => Array.isArray(data?.providers);
const INCOMPLETE_READ = new Error(
  "The gateway returned an incomplete model list or status. Try again.",
);

// Legacy query keys are not all gateway/org scoped. Remember only facts this
// hook validated for a scope, not arbitrary query.data. Keying by the actual
// Query keeps provenance across remounts but drops it on cache removal/GC and
// isolates QueryClients. Each scope retains its own last good read.
const retainedReads = new WeakMap();

function useRetainedRead(query, queryKey, scope, valid, enabled = true) {
  const client = useQueryClient();
  const cache = client.getQueryCache().find({ queryKey, exact: true });
  const retained = retainedReads.get(cache)?.get(scope);
  const retainedData = retained?.data;
  const [saved, setSaved] = useState(() => ({
    scope,
    confirmed: query.data === undefined,
    data: retainedData,
  }));
  let current = saved;
  if (saved.scope !== scope) {
    current = { scope, confirmed: false, data: retainedData };
    setSaved(current);
  } else if (
    saved.confirmed &&
    valid(query.data) &&
    saved.data !== query.data
  ) {
    current = { ...saved, data: query.data };
    setSaved(current);
  }

  const { refetch: read } = query;
  const refetch = useCallback(
    async (...args) => {
      setSaved((previous) =>
        previous.scope === scope
          ? { ...previous, checking: true, error: null }
          : previous,
      );
      const result = await read(...args);
      const error =
        result.error || (!valid(result.data) ? INCOMPLETE_READ : null);
      setSaved((previous) => {
        if (previous.scope !== scope) {
          return previous;
        }
        return error
          ? { ...previous, checking: false, error }
          : {
              scope,
              confirmed: true,
              data: result.data,
              checking: false,
            };
      });
      return result;
    },
    [read, scope, valid],
  );

  useEffect(() => {
    if (current.confirmed && valid(current.data)) {
      const scopes = retainedReads.get(cache) ?? new Map();
      scopes.set(scope, { data: current.data });
      retainedReads.set(cache, scopes);
    }
  }, [cache, scope, current.confirmed, current.data, valid]);

  useEffect(() => {
    if (enabled && !current.confirmed) void refetch();
  }, [enabled, current.confirmed, refetch]);

  const data = enabled ? current.data : undefined;
  const error = !enabled
    ? null
    : !current.confirmed
      ? current.error
      : query.error ||
        (query.isSuccess && !valid(query.data) ? INCOMPLETE_READ : null);
  return {
    ...query,
    data,
    error,
    refetch,
    isError: Boolean(error),
    isSuccess: Boolean(data) && !error,
    isPending: !data && !error,
    isLoading: !data && !error,
    isFetching: current.checking || query.isFetching,
  };
}

export function useModelReadScope(gatewayId) {
  const { currentOrganizationId } = useOrganization();
  return JSON.stringify([currentOrganizationId ?? null, gatewayId ?? null]);
}

export function useModelProviders(gatewayId, scope) {
  return useRetainedRead(
    useProviderHealth(gatewayId),
    ["agentcc-provider-health", gatewayId],
    scope,
    validProviders,
    Boolean(gatewayId),
  );
}

export const providerReadState = (providers) =>
  providers.error
    ? "error"
    : validProviders(providers.data)
      ? "ready"
      : "pending";
