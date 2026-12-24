import { useCallback, useMemo, useState } from "react";
import { useQueries, useQuery } from "@tanstack/react-query";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import { useTopicsLiveEnabled } from "../../topicsLiveFlag";
import { fetchTopicsConfig, isTopicsActive } from "../api/configApi";
import { topicsKeys } from "../api/topicsKeys";
import { readLiveTopics } from "../live/liveApi";
import { cohortCacheParams } from "../live/liveCohort";
import { currentWindow } from "../live/liveModel";
import { readTopicFilter } from "../topicSessionsLink";
import {
  readTopicColumnVisible,
  useTopicLookupStore,
  writeTopicColumnVisible,
} from "./observeTopicColumn";

// The map-only lens has no topics of its own to filter by.
const MAP_ONLY_LENS = "did";
const NOT_RETRIED = new Set([402, 403, 404, 409]);

/**
 * Whether Observe's Sessions or Trace list (`list`: "sessions" or
 * "traces") shows the Topic column, and what it needs: `{enabled, unit,
 * lenses, visible, setVisible, filterLens}`. The column shows only where
 * Topics is live for the project and the viewer reads it; `unit` is what
 * Topics counts (sessions, or traces for a project read by traces or
 * calls). `visible` is the viewer's own View columns choice.
 */
export function useObserveTopicColumn({ projectId, list }) {
  const hub = useInsightsHubEnabled();
  const live = useTopicsLiveEnabled();
  const insights = useFeatureAllowed(CAPABILITY.INSIGHTS, {
    enabled: Boolean(hub && live && projectId),
  });
  const canReadConfig = Boolean(
    hub && live && insights.allowed && !insights.isLoading && projectId,
  );
  const config = useQuery({
    queryKey: topicsKeys.config(projectId),
    queryFn: ({ signal }) => fetchTopicsConfig(projectId, signal),
    enabled: canReadConfig,
    staleTime: 60_000,
    retry: (failures, error) =>
      !NOT_RETRIED.has(Number(error?.statusCode ?? error?.response?.status)) &&
      failures < 1,
    meta: { errorHandled: true },
  });
  const refused = useTopicLookupStore((state) =>
    Boolean(projectId && state.unavailable[projectId]),
  );
  const [visible, setVisibleState] = useState(() =>
    readTopicColumnVisible(list),
  );
  const setVisible = useCallback(
    (next) => {
      setVisibleState(Boolean(next));
      writeTopicColumnVisible(list, Boolean(next));
    },
    [list],
  );
  const data = config.data;
  const unit = data?.unit === "traces" ? "traces" : "sessions";
  // The Sessions list of a project whose Topics counts traces has no topic
  // per row (a session holds several traces), so it shows no Topic column.
  const enabled = Boolean(
    canReadConfig &&
      !refused &&
      isTopicsActive(data, projectId) &&
      (list === "traces" || unit === "sessions"),
  );
  // Read from the address on each render, as the lists read their topic
  // filter (they render again on every address change, through their URL
  // state).
  const filterLens = readTopicFilter(globalThis.location?.search)?.lens ?? null;
  const lenses = useMemo(
    () =>
      (data?.lenses ?? []).filter(
        (lens) => lens?.id && lens.id !== MAP_ONLY_LENS,
      ),
    [data?.lenses],
  );
  return {
    enabled,
    unit,
    lenses,
    visible,
    setVisible,
    filterLens,
  };
}

const combine = (results) => ({
  data: results.map((result) => result.data ?? null),
  isLoading: results.some((result) => result.isLoading),
  isError: results.map((result) => result.isError),
});

const DAY_MS = 86400000;
const MENU_DAYS = 7;

/**
 * Each lens's topics for the Topic column's filter menu, read only while
 * the menu is open, from the overview the Topics tab reads: the 7 days to
 * the next whole hour, as the tab asks, so the menu shares the tab's kept
 * copies instead of a new window (and a full read) on every open. One
 * entry per lens, `null` until read.
 */
export function useLensTopics(projectId, lenses, enabled) {
  const end = currentWindow();
  const start = new Date(end - MENU_DAYS * DAY_MS).toISOString();
  return useQueries({
    queries: (lenses ?? []).map((lens) => {
      const params = {
        project_id: projectId,
        lens: lens.id,
        start,
        end: new Date(end).toISOString(),
      };
      return {
        queryKey: [
          ...topicsKeys.all,
          projectId,
          "overview",
          cohortCacheParams(params),
        ],
        queryFn: ({ signal }) => readLiveTopics("overview", params, signal),
        enabled: Boolean(enabled && projectId),
        staleTime: 60_000,
        retry: false,
        meta: { errorHandled: true },
      };
    }),
    combine,
  });
}
