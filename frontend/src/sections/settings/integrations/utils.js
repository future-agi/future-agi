/**
 * Extract a user-friendly error message from an API error object.
 * Handles the standard { response: { data: { result, message, error } } } shape
 * returned by axios mutation errors.
 */
export function getErrorMessage(error, fallback = "Something went wrong") {
  if (!error) return null;
  const data = error?.response?.data ?? error;
  const msg =
    data?.result ||
    data?.message ||
    data?.error ||
    data?.detail ||
    error?.message;
  return typeof msg === "string" ? msg : fallback;
}

/**
 * Unwrap a standard API response to get the inner result.
 * Handles { data: { result: ... } } or { data: ... } shapes.
 */
export function unwrapResponse(response) {
  const raw = response?.data;
  return raw?.result ?? raw;
}

export const SYNC_IN_PROGRESS_STATUSES = ["syncing", "backfilling"];
export const CONNECTION_SYNC_POLL_MS = 5000;

/**
 * `refetchInterval` for the connection detail query: keep refetching while a
 * sync or backfill is under way, so the page picks up the worker's final
 * ACTIVE or ERROR state (and re-enables Sync Now) without a reload.
 */
export function connectionSyncPollInterval(query) {
  const status = unwrapResponse(query?.state?.data)?.status;
  return SYNC_IN_PROGRESS_STATUSES.includes(status)
    ? CONNECTION_SYNC_POLL_MS
    : false;
}
