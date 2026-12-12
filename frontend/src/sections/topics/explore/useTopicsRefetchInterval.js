import { useEffect, useState } from "react";
import { getStorage } from "src/hooks/use-local-storage";

// Topics numbers follow the Observe "Auto refresh" setting: the switch in the
// Observe header saves `autoRefresh` in local storage, and every Topics query
// refetches every 10 seconds while it is on. The hub has no switch of its
// own, so a change made on an Observe page (this tab or another one) is
// picked up on the storage event, on focus, or when the tab shows again.
//
// React Query keeps hidden tabs quiet (refetchIntervalInBackground is false
// by default). Report-bridge callers pass { live: false }: a finished report
// does not change.

export const TOPICS_REFETCH_MS = 10000;
export const AUTO_REFRESH_KEY = "autoRefresh";

export function isObserveAutoRefreshOn() {
  return getStorage(AUTO_REFRESH_KEY) === true;
}

/** 10000 while Observe auto refresh is on, else false (React Query's off). */
export function useTopicsRefetchInterval(projectId, { live = true } = {}) {
  const [on, setOn] = useState(isObserveAutoRefreshOn);

  useEffect(() => {
    const sync = () => setOn(isObserveAutoRefreshOn());
    const onStorage = (event) => {
      if (event.key === AUTO_REFRESH_KEY || event.key === null) sync();
    };
    window.addEventListener("storage", onStorage);
    window.addEventListener("focus", sync);
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.removeEventListener("storage", onStorage);
      window.removeEventListener("focus", sync);
      document.removeEventListener("visibilitychange", sync);
    };
  }, []);

  if (!projectId || !live) return false;
  return on ? TOPICS_REFETCH_MS : false;
}

export default useTopicsRefetchInterval;
