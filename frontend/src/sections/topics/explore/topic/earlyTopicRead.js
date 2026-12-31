import { useContext, useEffect } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { fetchTopicsConfig } from "../api/configApi";
import { topicsKeys } from "../api/topicsKeys";
import { prefetchTopicDetail } from "../api/topicApi";

const loadLiveDetail = () => import("./LiveTopicDetail");
const QUIET = { upgradeRefusalHandled: true };

/**
 * A live topic page's code and its reads (E10: its header and strip, and
 * the whole page), started as soon as the hub
 * opens on it, rather than once the project's details, the flags and the
 * page's own code have loaded. Only for a link that names its whole scope
 * (its window and measure, as the Topics list's links do) with no saved
 * filters and once settings confirm Topics is live, on the key the page reads,
 * so the page finds the read under way. `topicId` null starts nothing; `lens`
 * is the address's, as the page sends it.
 */
export function useEarlyTopicRead(projectId, topicId, params, lens = null) {
  const client = useContext(QueryClientContext);
  const start = params?.get("start");
  const end = params?.get("end");
  const measure = params?.get("measure");
  const compare = params?.get("compare") || "prev7";
  const report = params?.get("source") === "report" || params?.has("run");
  const scoped =
    Boolean(projectId && topicId && start && end && measure) &&
    !params.has("cohort") &&
    !report;
  useEffect(() => {
    if (!scoped || !client) return undefined;
    let gone = false;
    loadLiveDetail().catch(() => {});
    client
      .fetchQuery({
        queryKey: topicsKeys.config(projectId),
        queryFn: ({ signal }) => fetchTopicsConfig(projectId, signal, QUIET),
        meta: { errorHandled: true },
      })
      .then((config) => {
        if (gone || config?.status !== "live") return;
        prefetchTopicDetail(client, projectId, topicId, {
          start,
          end,
          measure,
          compare,
          lens,
        });
      })
      .catch(() => {});
    return () => {
      gone = true;
    };
  }, [client, projectId, topicId, scoped, start, end, measure, compare, lens]);
}
