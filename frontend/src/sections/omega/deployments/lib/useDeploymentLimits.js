import { useQuery } from "@tanstack/react-query";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, retryRead, useScope } from "../api/queries";

/**
 * What the server allows here, as its deployment list says it:
 * { maxReplicas: number | null, envTotalBytes, ... }. `maxReplicas` null means
 * scaling is not set up. Empty for a server that does not report limits: then
 * the page sets none of its own and shows the server's reason when it refuses.
 */
export function useDeploymentLimits() {
  const api = useDeploymentsApi();
  const scope = useScope();
  const { data } = useQuery({
    queryKey: [...deploymentKeys.all(scope), "limits"],
    queryFn: () => api.limits(),
    staleTime: 60_000,
    retry: retryRead,
    meta: { errorHandled: true },
  });
  return data || NONE;
}

const NONE = Object.freeze({});
