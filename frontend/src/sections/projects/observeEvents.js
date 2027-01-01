export const OBSERVE_LIST_REFRESH_EVENT = "observe-list-refresh";
export const OBSERVE_PAGE_CHANGED_EVENT = "observe-page-changed";

export const PASSIVE_LIST_REFRESH_INTERVAL_MS = 30_000;
export const FOCUS_LIST_REFRESH_MIN_GAP_MS = 5_000;

let lastPassiveRefreshAt = 0;

export const resetPassiveListRefreshThrottle = () => {
  lastPassiveRefreshAt = 0;
};

export const markPassiveListRefresh = (now = Date.now()) => {
  lastPassiveRefreshAt = now;
};

export const canRunPassiveListRefresh = (
  minGapMs = FOCUS_LIST_REFRESH_MIN_GAP_MS,
  now = Date.now(),
) => now - lastPassiveRefreshAt >= minGapMs;

export const dispatchObservePageChanged = (page, detail = {}) => {
  if (typeof window === "undefined") return;
  window.dispatchEvent(
    new CustomEvent(OBSERVE_PAGE_CHANGED_EVENT, {
      detail: { ...detail, page },
    }),
  );
};
