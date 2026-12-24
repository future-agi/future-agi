import { useQuery } from "@tanstack/react-query";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, retryRead, useScope } from "../api/queries";

/**
 * What the server allows a new deployment -> { limits, reread }; an existing one
 * says it in its own detail (redeployBase in ./redeploy.js). `limits` is
 * { maxReplicas: number | null, envTotalBytes, ... }; `maxReplicas` null means
 * scaling is not set up. Empty for a server that does not report limits: then
 * the page sets none of its own and shows the server's reason when it refuses.
 * `reread` asks again, after a refusal for example.
 */
export function useDeploymentLimits() {
  const api = useDeploymentsApi();
  const scope = useScope();
  const { data, refetch } = useQuery({
    queryKey: [...deploymentKeys.all(scope), "limits"],
    queryFn: () => api.limits(),
    staleTime: 60_000,
    retry: retryRead,
    meta: { errorHandled: true },
  });
  return { limits: data || NONE, reread: refetch };
}

const NONE = Object.freeze({});
