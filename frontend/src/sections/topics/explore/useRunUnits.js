import { useQuery } from "@tanstack/react-query";
import {
  collectRunUnits,
  insightsKeys,
} from "src/sections/projects/Insights/insightsApi";
import { useTopicsExploreEnabled } from "../topicsExploreFlag";

// Every analysed session of a run, read a page at a time, for the Topics
// measures. The paged read in insightsApi.js keeps `{units, total}` under
// params; this one keeps the whole list under its own key.
export const runUnitsKey = (runId) => insightsKeys.units(runId, "all");

/**
 * Every analysed unit of a finished run, as an array. Reads only while the
 * explore views are on and `enabled`.
 */
export function useRunUnits(runId, { enabled = true } = {}) {
  const exploreOn = useTopicsExploreEnabled();
  return useQuery({
    queryKey: runUnitsKey(runId),
    queryFn: ({ signal }) => collectRunUnits(runId, {}, signal),
    enabled: Boolean(runId) && enabled && exploreOn,
    staleTime: 60_000,
    meta: { errorHandled: true },
  });
}
