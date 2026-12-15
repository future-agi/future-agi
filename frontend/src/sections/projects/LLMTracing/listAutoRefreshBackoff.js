// While the list endpoint answers 503 (temporarily unavailable), the opt-in
// 10-second auto refresh would keep sending the same read and turn one busy
// period into a burst. After a run of 503s the automatic ticks back off; a
// manual reload is never delayed and starts over at the normal cadence.
// Other failures never slow the ticks down, and never cut a run short.

/** Consecutive 503s before automatic ticks start to be skipped. */
const LIST_AUTO_REFRESH_BACKOFF_AFTER = 2;
/** Wait after the first backed-off failure; doubles per further 503. */
const LIST_AUTO_REFRESH_BACKOFF_BASE_MS = 20_000;
/** Longest wait between automatic reads while the 503s continue. */
export const LIST_AUTO_REFRESH_BACKOFF_MAX_MS = 5 * 60_000;
// Interval ticks are not exact, and a fast 503 is recorded a moment after the
// tick that sent it. Without this slack such a failure would always slip one
// extra 10-second tick past its wait.
const LIST_AUTO_REFRESH_BACKOFF_SLACK_MS = 1_000;

/**
 * The app's axios rejects with the error body plus `statusCode`; a raw Axios
 * error carries `response.status`. Accept either shape.
 */
export const isServiceUnavailableError = (error) =>
  Number(error?.response?.status ?? error?.statusCode) === 503;

/** How long automatic ticks wait after this many consecutive 503s. */
export const listAutoRefreshBackoffMs = (consecutiveFailures) => {
  if (
    !Number.isInteger(consecutiveFailures) ||
    consecutiveFailures < LIST_AUTO_REFRESH_BACKOFF_AFTER
  ) {
    return 0;
  }
  const doublings = consecutiveFailures - LIST_AUTO_REFRESH_BACKOFF_AFTER;
  return Math.min(
    LIST_AUTO_REFRESH_BACKOFF_BASE_MS * 2 ** Math.min(doublings, 16),
    LIST_AUTO_REFRESH_BACKOFF_MAX_MS,
  );
};

/**
 * Per-grid backoff state for automatic list refreshes.
 *
 * - `recordFailure(error)`: a 503 extends the run of consecutive failures
 *   (the same error object, shared by duplicate block requests, counts
 *   once). Any other error leaves the state as it is: it neither adds to the
 *   run nor ends it, so a proxy 502/504 or a dropped connection in the
 *   middle of an overload does not restart the 10-second cadence.
 * - `recordSuccess()` / `reset()`: back to the normal cadence. Only a
 *   successful read or a deliberate reload ends a run.
 * - `shouldSkipAutoRefresh()`: true while an automatic tick must wait.
 */
export const createListAutoRefreshBackoff = ({
  now = () => Date.now(),
} = {}) => {
  let consecutiveFailures = 0;
  let waitUntil = 0;
  let lastCountedError = null;

  const reset = () => {
    consecutiveFailures = 0;
    waitUntil = 0;
    lastCountedError = null;
  };

  return {
    recordFailure: (error) => {
      if (!isServiceUnavailableError(error)) return;
      if (error === lastCountedError) return;
      lastCountedError = error;
      consecutiveFailures += 1;
      const waitMs = listAutoRefreshBackoffMs(consecutiveFailures);
      waitUntil = waitMs > 0 ? now() + waitMs : 0;
    },
    recordSuccess: reset,
    reset,
    shouldSkipAutoRefresh: () =>
      waitUntil > 0 && now() + LIST_AUTO_REFRESH_BACKOFF_SLACK_MS < waitUntil,
    consecutiveFailures: () => consecutiveFailures,
  };
};
