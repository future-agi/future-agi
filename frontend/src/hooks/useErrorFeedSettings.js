import { CAPABILITY, useCapabilities } from "./useCapabilities";

// Use the same capabilities response for the deployment and the entitlement.
// Cloud keeps its existing settings even when a plan limits the alert editor.
export function useErrorFeedSettings(enabled = true) {
  const { data, isLoading, isError } = useCapabilities({ enabled });
  const isCloud = data?.display_mode === "cloud";
  const allowed = data?.features?.[CAPABILITY.ERROR_FEED]?.allowed;
  let lockReason = null;
  if (!isCloud) {
    if (isLoading) {
      lockReason = "Checking Error Feed access…";
    } else if (isError || typeof allowed !== "boolean") {
      lockReason = "Could not verify Error Feed access. Please try again.";
    } else if (!allowed) {
      lockReason =
        "Error Feed is locked. Sampling and Slack alerts require a self-hosted Enterprise license that includes Error Feed.";
    }
  }
  return { isCloud, lockReason };
}
