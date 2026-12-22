import { useContext, useEffect } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { prefetchTopicDetail } from "../api/topicApi";

const loadLiveDetail = () => import("./LiveTopicDetail");

/**
 * A live topic page's code and its reads (E10: its header and strip, and
 * the whole page), started as soon as the hub
 * opens on it, rather than once the project's details, the flags and the
 * page's own code have loaded. Only for a link that names its whole scope
 * (its window and measure, as the Topics list's links do) with no saved
 * filters, on the key the page reads, so the page finds the read under way.
 * `topicId` null starts nothing; `lens` is the address's, as the page sends
 * it.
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
    if (!scoped) return;
    loadLiveDetail().catch(() => {});
    prefetchTopicDetail(client, projectId, topicId, {
      start,
      end,
      measure,
      compare,
      lens,
    });
  }, [client, projectId, topicId, scoped, start, end, measure, compare, lens]);
}
