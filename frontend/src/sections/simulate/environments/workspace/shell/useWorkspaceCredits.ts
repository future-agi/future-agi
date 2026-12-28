import { useEffect, useRef } from "react";

import { useCreditExhaustion } from "src/hooks/use-credit-exhaustion";

/** The credit banner's state: a refusal of an action on this page, or the job's own usage limit. */
export default function useWorkspaceCredits(usageLimit: unknown) {
  const {
    exhaustionError,
    handleError: handleCreditError,
    handleUpgradeClick,
    handleDismiss: dismissCreditBanner,
    clearError: clearCreditError,
  } = useCreditExhaustion({
    feature: "hosted_harness",
    openUpgradeInNewTab: false,
  });
  const hadRemoteUsageLimit = useRef(false);
  useEffect(() => {
    if (usageLimit) {
      if (!hadRemoteUsageLimit.current) {
        hadRemoteUsageLimit.current = true;
        handleCreditError(usageLimit);
      }
    } else if (hadRemoteUsageLimit.current) {
      hadRemoteUsageLimit.current = false;
      clearCreditError();
    }
  }, [usageLimit, handleCreditError, clearCreditError]);

  return {
    exhaustionError,
    handleCreditError,
    handleUpgradeClick,
    dismissCreditBanner,
  };
}
