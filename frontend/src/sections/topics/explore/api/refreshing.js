import { errorStatus } from "./configApi";

// After a new batch of sessions, the server answers a page someone read
// lately with its last build, up to 15 minutes old, and builds the next
// behind it. The answer then says `refreshing` (a map in its `meta`): the
// page asks again until the newer one is in, without a reload.

// How often it asks, and how many times at most (about two minutes), so a
// build that keeps failing is not asked for without end.
export const REFRESH_POLL_MS = 5000;
export const REFRESH_POLLS = 24;
// The answers that take a page off the screen even while a newer one is
// asked for: the reader may no longer see it.
const REFUSED = new Set([401, 402, 403, 404, 409]);

/** Whether the answer is an earlier build with the next on its way. */
export const isRefreshing = (data) =>
  data?.refreshing === true || data?.meta?.refreshing === true;

/** A read's refetchInterval while it waits for the newer build, else false. */
export function refreshPoll(state) {
  return isRefreshing(state?.data) &&
    !state?.error &&
    (state?.dataUpdateCount ?? 0) < REFRESH_POLLS
    ? REFRESH_POLL_MS
    : false;
}

/**
 * `read()`, for `queryKey`. A page on the screen, asked for again only to
 * get a newer one, stays as it is (and is no longer waited for) when that
 * read fails, unless the reader may no longer see it.
 */
export async function readNewer(read, client, queryKey, signal) {
  try {
    return await read();
  } catch (error) {
    const drawn = client.getQueryData(queryKey);
    if (
      !isRefreshing(drawn) ||
      signal?.aborted ||
      REFUSED.has(errorStatus(error))
    )
      throw error;
    return drawn.meta?.refreshing === true
      ? { ...drawn, meta: { ...drawn.meta, refreshing: false } }
      : { ...drawn, refreshing: false };
  }
}
