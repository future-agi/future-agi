import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useWhyExplainerFlag } from "./whyExplainerFlag";

// How many changes a project had in the last week, for the small "N changes"
// counts beside the hub's tabs and lists. It reads only with the
// whyExplainer flag (and so the hub flag) on and the Insights licence, and
// any failed read (a 503 when the read is busy), or a source that could not
// be read, hides the count.

export const CHANGE_COUNT_DAYS = 7;
export const CHANGE_COUNT_STALE_MS = 10 * 60 * 1000;

const HOUR_MS = 3600 * 1000;
const WEEK_MS = CHANGE_COUNT_DAYS * 24 * HOUR_MS;

export const changeCountKeys = {
  count: (projectId, end) => ["why", "change-count", projectId, end],
};

/**
 * The read for the CHANGE_COUNT_DAYS days before `now`. It asks for whole
 * hours, from the hour the week starts in to the next full hour, so the
 * read's key (its end) holds still within an hour. `since` is the week's
 * own start: changes before it, in its first partial hour, are not counted.
 */
export function changeWindow(now = Date.now()) {
  const end = Math.ceil(now / HOUR_MS) * HOUR_MS;
  const start = Math.floor((now - WEEK_MS) / HOUR_MS) * HOUR_MS;
  return {
    start: new Date(start).toISOString(),
    end: new Date(end).toISOString(),
    since: new Date(now - WEEK_MS).toISOString(),
  };
}

const hasId = (event) =>
  Boolean(event) &&
  typeof event === "object" &&
  event.id !== undefined &&
  event.id !== null &&
  String(event.id) !== "";

/**
 * The number of changes in an events read's result, or null when it is not
 * known: a source could not be read (the count would be too low), or the
 * result has no list of changes. Only a change at or after `since` (an ISO
 * time) counts, when given.
 */
export function countChanges(result, since) {
  const sources = result?.sources;
  if (
    Array.isArray(sources) &&
    sources.some((source) => source?.state === "unavailable")
  ) {
    return null;
  }
  const events = result?.events;
  // 0 means a list that came back empty, never an answer without one.
  if (!Array.isArray(events)) return null;
  const from = since ? Date.parse(since) : null;
  // A change with no readable time can't be placed in the week.
  const inWeek = (event) => from === null || Date.parse(event.at) >= from;
  return events.filter((event) => hasId(event) && inWeek(event)).length;
}

/**
 * The number of changes in the window, or null when it is not known (see
 * countChanges). The path is resolved inside the read, so a path missing
 * from the generated contract fails the read instead of the render.
 */
export async function fetchChangeCount(projectId, range, signal) {
  const response = await axios.get(apiPath("/tracer/why/events/"), {
    params: { project_id: projectId, start: range.start, end: range.end },
    signal,
  });
  return countChanges(response?.data?.result, range.since);
}

/**
 * `{ count, isLoading }`: the project's changes in the last week, or a null
 * count when it is not to be shown (flag off, no licence, no project, still
 * loading, the read failed, or a source could not be read).
 */
export function useChangeCount(projectId) {
  const flag = useWhyExplainerFlag();
  const licence = useFeatureAllowed(CAPABILITY.INSIGHTS);
  const enabled = Boolean(projectId) && flag.enabled && licence.allowed;
  const range = changeWindow();
  // The key holds only the hour-rounded end, so a cached count keeps the
  // `since` of its own read: its week can start up to the stale time early.
  const query = useQuery({
    queryKey: changeCountKeys.count(projectId, range.end),
    queryFn: ({ signal }) => fetchChangeCount(projectId, range, signal),
    enabled,
    staleTime: CHANGE_COUNT_STALE_MS,
    refetchOnWindowFocus: false,
    // A count is a hint: a failed read hides it rather than trying again.
    retry: false,
    // Hidden, not reported: the app's query error toast stays quiet too.
    meta: { errorHandled: true },
  });
  // A failed refetch keeps the old data in the query; it still hides.
  const shown = enabled && query.status === "success";
  return {
    count: shown && Number.isFinite(query.data) ? query.data : null,
    isLoading: enabled && query.isLoading,
  };
}
