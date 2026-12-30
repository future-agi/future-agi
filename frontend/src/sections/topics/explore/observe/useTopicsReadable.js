import { useQuery } from "@tanstack/react-query";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import { useTopicsLiveEnabled } from "../../topicsLiveFlag";
import { fetchTopicsConfig, isTopicsActive } from "../api/configApi";
import { topicsKeys } from "../api/topicsKeys";
import { useTopicLookupStore } from "./observeTopicColumn";

const NOT_RETRIED = new Set([402, 403, 404, 409]);
// Nobody asked for Topics here: an edition without it is not told to upgrade.
const QUIET = { upgradeRefusalHandled: true };

/**
 * Whether this person reads Topics of the project outside of Insights: the
 * switches are on, the plan has it, and Topics is live there. Observe's lists
 * ask before they show the Topic column, and the session screen before it asks
 * for a reading. `{readable, asking, unit, config}`: `asking` while that is not
 * known yet, `unit` is what Topics counts (sessions, or traces for a project
 * read by traces or calls). Nothing is asked while `enabled` is false, nor of a
 * project that refused before.
 */
export function useTopicsReadable(projectId, { enabled = true } = {}) {
  const hub = useInsightsHubEnabled();
  const live = useTopicsLiveEnabled();
  const wanted = Boolean(enabled && hub && live && projectId);
  const insights = useFeatureAllowed(CAPABILITY.INSIGHTS, { enabled: wanted });
  const canReadConfig = Boolean(
    wanted && insights.allowed && !insights.isLoading,
  );
  const { data, isLoading } = useQuery({
    queryKey: topicsKeys.config(projectId),
    queryFn: ({ signal }) => fetchTopicsConfig(projectId, signal, QUIET),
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
  return {
    readable: canReadConfig && !refused && isTopicsActive(data, projectId),
    asking: wanted && !refused && Boolean(insights.isLoading || isLoading),
    unit: data?.unit === "traces" ? "traces" : "sessions",
    config: data,
  };
}
