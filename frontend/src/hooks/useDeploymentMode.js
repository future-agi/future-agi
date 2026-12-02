/**
 * Deployment mode hook — detects oss / ee / cloud from backend.
 *
 * Uses React Query cache (staleTime: Infinity) — fetches once, shared globally.
 * No Context/Provider needed.
 *
 * Usage:
 *   const { isOSS, isCloud, isEE } = useDeploymentMode();
 */

import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import { markAuthTiming } from "src/utils/authPageTiming";

export function useDeploymentMode() {
  const { data, isLoading, isSuccess } = useQuery({
    queryKey: ["deployment-info"],
    queryFn: async () => {
      const response = await axios.get(endpoints.settings.v2.deploymentInfo);
      markAuthTiming("deployment_info_ms");
      return response;
    },
    select: (res) => res.data?.result,
    staleTime: Infinity,
    retry: 1,
  });

  const mode = data?.mode || "oss";

  return {
    mode,
    hostUpdateStatus: data?.host_update_status === true,
    isCloud: mode === "cloud",
    isOSS: mode === "oss",
    isEE: mode === "ee",
    isLoading,
    isSuccess,
  };
}

export function usePostLoginPath() {
  const { isOSS } = useDeploymentMode();

  const returnTo = localStorage.getItem("redirectUrl");
  if (returnTo) return returnTo;
  return isOSS ? paths.dashboard.getstarted : paths.dashboard.falconAI;
}
