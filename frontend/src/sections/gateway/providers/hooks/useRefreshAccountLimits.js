import { useCallback, useState } from "react";
import { enqueueSnackbar } from "notistack";

import { useRefreshPoolUsage } from "./useAccountPools";

const accountsText = (n) => `${n} ${n === 1 ? "account" : "accounts"}`;

function outcome(results) {
  const failed = results.filter((r) => r.status === "rejected").length;
  if (failed) {
    return [
      `Limits of ${failed} of ${accountsText(results.length)} could not be refreshed`,
      "warning",
    ];
  }
  if (results.every((r) => r.value?.supported === false)) {
    return [
      "This gateway can't ask providers for limits. Showing what it last saw.",
      "info",
    ];
  }
  return [`Limits refreshed for ${accountsText(results.length)}`, "success"];
}

/** Asks the providers for the accounts' limits now, and says how it went. */
export function useRefreshAccountLimits() {
  const { mutateAsync } = useRefreshPoolUsage();
  const [refreshing, setRefreshing] = useState(false);
  const refresh = useCallback(
    async (accounts) => {
      if (!accounts.length) return;
      setRefreshing(true);
      const results = await Promise.allSettled(
        accounts.map((account) => mutateAsync(account.id)),
      );
      setRefreshing(false);
      const [message, variant] = outcome(results);
      enqueueSnackbar(message, { variant });
    },
    [mutateAsync],
  );
  return { refreshing, refresh };
}
