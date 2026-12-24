import { useQuery, useQueryClient } from "@tanstack/react-query";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, retryRead, useScope } from "../api/queries";

const NONE = Object.freeze({});

/** The server does not know this path, or the app does not offer it. */
const isNotOffered = (error) =>
  error?.status === 404 || error?.reason === "route_not_in_manifest";

/**
 * What the server allows a new deployment -> { limits, reread }; an existing one
 * says it in its own detail (redeployBase in ./redeploy.js). `limits` is
 * { maxReplicas: number | null, envTotalBytes, ... }; `maxReplicas` null means
 * scaling is not set up. Empty for a server that does not report limits: then
 * the page sets none of its own and shows the server's reason when it refuses.
 * `reread` asks again, after a refusal for example.
 *
 * A server that does not offer the path does not say either. That is kept like
 * an answer, else the page would ask again at each return to the tab, but it
 * does not take back a limit that was read before: while a server is replaced,
 * for example, one read can be refused and the next one answered.
 */
export function useDeploymentLimits() {
  const api = useDeploymentsApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  const queryKey = [...deploymentKeys.all(scope), "limits"];
  const { data, refetch } = useQuery({
    queryKey,
    queryFn: async () => {
      try {
        return await api.limits();
      } catch (error) {
        const known = queryClient.getQueryData(queryKey) ?? NONE;
        if (isNotOffered(error) && Object.keys(known).length === 0) return NONE;
        throw error;
      }
    },
    staleTime: 60_000,
    retry: retryRead,
    meta: { errorHandled: true },
  });
  return { limits: data || NONE, reread: refetch };
}
