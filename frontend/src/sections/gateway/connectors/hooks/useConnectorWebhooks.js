import { useCallback, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// The webhook events of a connection, each with its address and the kind of
// signing secret it uses (GET /agentcc/connectors/servers/{server_id}/webhooks/).
// The answer never holds a secret.
export const CONNECTOR_WEBHOOKS_QUERY_KEY = "gateway-connector-webhooks";

const NOT_CONNECTED = "connector_not_connected";
const url = (serverId, action = "") =>
  `${endpoints.gateway.connectorWebhooks(serverId)}${action}`;

export function useConnectorWebhooks(
  serverId,
  { orgId, viewerId, status } = {},
) {
  const queryClient = useQueryClient();
  // The status of the connection is part of the key: signing in or out is read
  // again, and one member's own account never shows for another.
  const queryKey = [
    CONNECTOR_WEBHOOKS_QUERY_KEY,
    orgId,
    viewerId,
    serverId,
    status,
  ];
  const query = useQuery({
    queryKey,
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(url(serverId), { signal });
      if (!Array.isArray(data?.result?.events))
        throw new Error("Invalid webhook setup");
      return data.result;
    },
    enabled: Boolean(serverId),
    retry: false,
    meta: { errorHandled: true },
    staleTime: 0,
    gcTime: 0,
    refetchOnReconnect: false,
  });
  return {
    setup: query.data,
    isPending: query.isPending,
    isError: query.isError,
    notConnected:
      (query.error?.response?.data?.code ?? query.error?.code) ===
      NOT_CONNECTED,
    refetch: query.refetch,
    keep: (result) => queryClient.setQueryData(queryKey, result),
  };
}

// The calls that carry a secret, one way or the other. Not React Query
// mutations on purpose, as useStoreOwnOAuthClient: a mutation keeps its
// variables and its answer in the query client's cache.
export function useWebhookSecret(serverId) {
  const [isPending, setPending] = useState(false);
  const run = useCallback(async (request) => {
    setPending(true);
    try {
      const { data } = await request();
      return data.result;
    } finally {
      setPending(false);
    }
  }, []);
  return {
    isPending,
    reveal: (event) =>
      run(() => axios.post(url(serverId, "reveal/"), { event })),
    rotate: (event) =>
      run(() => axios.post(url(serverId, "rotate/"), { event })),
    save: (event, secret) =>
      run(() => axios.put(url(serverId, "vendor-secret/"), { event, secret })),
    clear: (event) =>
      run(() =>
        axios.delete(url(serverId, "vendor-secret/"), { params: { event } }),
      ),
  };
}
