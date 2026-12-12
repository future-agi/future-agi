import { useMemo, useState } from "react";
import { boundedReader } from "../boundedReader";
import { useQueries } from "@tanstack/react-query";
import {
  fetchConfig,
  insightsKeys,
  useInsightsConfigs,
  useInsightsRun,
} from "src/sections/projects/Insights/insightsApi";
import {
  isTopicSource,
  pickSources,
  topicsOverview,
} from "./topicsFromInsights";

// Topics' reads, wrapping the Insights reads until /tracer/topics/ exists.

// Module-level, so useQueries keeps the combined result while no query
// result changes.
const combineDetails = (results) => ({
  data: results.map((q) => q.data).filter(Boolean),
  isLoading: results.some((q) => q.isLoading),
  isError: results.some((q) => q.isError),
  refetch: () =>
    Promise.all(results.filter((q) => q.isError).map((q) => q.refetch())),
});

/** Per lens id, `{config, run}` of the report it shows, or null. */
export function useTopicSources(projectId) {
  const configs = useInsightsConfigs(projectId);
  const [readConfig] = useState(() => boundedReader(fetchConfig));
  const list = configs.data;
  // The list holds each report's latest run only; when that one is not
  // finished, the report's run list may hold an older finished run.
  const details = useQueries({
    queries: (list ?? [])
      .filter(
        (c) =>
          isTopicSource(c) &&
          c.latest_run &&
          c.latest_run.status !== "completed",
      )
      .map((c) => ({
        queryKey: insightsKeys.config(c.id),
        queryFn: ({ signal }) => readConfig(c.id, signal),
        meta: { errorHandled: true },
      })),
    combine: combineDetails,
  });
  const sources = useMemo(() => {
    const byId = new Map(details.data.map((d) => [d.id, d]));
    return pickSources((list ?? []).map((c) => byId.get(c.id) ?? c));
  }, [list, details.data]);
  return {
    sources,
    isLoading: configs.isLoading || details.isLoading,
    // A failed detail read would fall back to the unfinished latest run and
    // hide an older finished one, so it counts as an error too.
    isError: configs.isError || details.isError,
    refetch: () => Promise.all([configs.refetch(), details.refetch()]),
  };
}

/** One lens: its report (`source`), finished `run` and `overview`, or null. */
export function useTopicsOverview(projectId, lensId) {
  const list = useTopicSources(projectId);
  const source = list.sources[lensId] ?? null;
  const runQuery = useInsightsRun(source?.run?.id);
  const run = runQuery.data?.status === "completed" ? runQuery.data : null;
  const overview = useMemo(
    () => (run && source ? topicsOverview(lensId, source.config, run) : null),
    [lensId, source, run],
  );
  return {
    source,
    run,
    overview,
    isLoading: list.isLoading || runQuery.isLoading,
    isError: list.isError || runQuery.isError,
    // The list read and settled: `source` is the lens's report even while
    // its run's own read loads or fails.
    listOk: !list.isLoading && !list.isError,
    refetch: () =>
      list.isError || !source?.run ? list.refetch() : runQuery.refetch(),
  };
}
