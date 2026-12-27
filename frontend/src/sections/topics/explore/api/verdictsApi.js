import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { topicsKeys } from "./topicsKeys";

// What people say of a conversation's reading: right, or wrong and where it
// really broke. Every person has one word on a reading; the newest one stands
// for it. The transcript brings them along; this small read finds what others
// said meanwhile.

const NOT_RETRIED = new Set([400, 402, 403, 404, 409, 429]);
const REFETCH_MS = 30_000;

const result = (response) => response?.data?.result ?? null;

/** Not asked again: what the server refused, and what failed three times. */
export const retryVerdict = (count, error) =>
  !NOT_RETRIED.has(Number(error?.statusCode ?? error?.response?.status)) &&
  count < 2;

/** GET /tracer/topics/verdicts/: `{unit_id, lens, read_at, verdicts}`. */
export async function fetchVerdicts({ projectId, lens, id }, signal) {
  const response = await axios.get(apiPath("/tracer/topics/verdicts/"), {
    params: { project_id: projectId, unit_id: id, lens },
    signal,
    // It is read again and again by itself, also in Observe.
    upgradeRefusalHandled: true,
  });
  return result(response);
}

/**
 * POST /tracer/topics/verdicts/: keeps `word` (`{verdict, nothing_broke,
 * turn}`), or takes back what one said before (null), of the reading of
 * `readAt`. Answers like the read.
 */
export async function saveVerdict({ projectId, lens, id, readAt, word }) {
  const response = await axios.post(apiPath("/tracer/topics/verdicts/"), {
    project_id: projectId,
    unit_id: id,
    lens,
    read_at: readAt,
    verdict: word?.verdict ?? null,
    nothing_broke: Boolean(word?.nothing_broke),
    turn: word?.turn ?? null,
  });
  return result(response);
}

/** What people say of one reading, as React Query takes it. */
export const verdictsQuery = ({ projectId, lens, id, readAt }) => ({
  queryKey: topicsKeys.verdicts(projectId, lens, id, readAt),
  queryFn: ({ signal }) => fetchVerdicts({ projectId, lens, id }, signal),
  staleTime: REFETCH_MS,
  refetchInterval: REFETCH_MS,
  retry: retryVerdict,
  // Nobody misses it when it fails: the page has the words it was sent.
  meta: { errorHandled: true },
});
