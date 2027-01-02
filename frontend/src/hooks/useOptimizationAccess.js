import { CAPABILITY, useCapabilities } from "./useCapabilities";

// Only starting a new run needs a license. Cloud keeps its existing plan
// handling, and neither history nor the prompt editor uses this hook.
export function useOptimizationAccess() {
  const { data, isLoading, isError } = useCapabilities({ staleTime: 60_000 });
  const feature = data?.features?.[CAPABILITY.OPTIMIZATION];
  const cloud =
    data?.deployment_flavor === "cloud_image" || data?.display_mode === "cloud";

  let reason = "";
  if (!cloud) {
    if (isLoading) {
      reason = "Checking access…";
    } else if (
      isError ||
      typeof feature?.allowed !== "boolean" ||
      feature.reason_code === "RESOLVER_UNAVAILABLE"
    ) {
      reason = "Could not check optimization access";
    } else if (!feature.allowed) {
      reason = "Enterprise license required";
    }
  }

  return {
    blocked: Boolean(reason),
    reason,
    /** @param {string} action */
    label: (action) => (reason ? `${action} · ${reason}` : action),
  };
}
