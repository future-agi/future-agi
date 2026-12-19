import { useContext, useEffect } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { prefetchTopicDetail } from "../api/topicApi";
import { DEFAULT_PERIOD, reportWindow } from "../live/liveModel";

const loadLiveDetail = () => import("./LiveTopicDetail");

const HOUR = 3600000;

/**
 * A live topic page's code and its reads (E10: its header and strip, and
 * the whole page), started as soon as the hub
 * opens on it, rather than once the project's details, the flags and the
 * page's own code have loaded. Only for a link with no saved filters, on
 * the key the page reads, so the page finds the read under way. A link
 * without a window or a measure reads what the page opens on then: the
 * Topics list's default period ending on the next whole hour, and the
 * grouping's default measure. So a topic that is not there (or not in this
 * grouping) says so as soon as its read answers. `topicId` null starts
 * nothing; `lens` is the address's, as the page sends it.
 */
export function useEarlyTopicRead(projectId, topicId, params, lens = null) {
  const client = useContext(QueryClientContext);
  const given = { start: params?.get("start"), end: params?.get("end") };
  // Half a window is the page's to resolve; none is its default one.
  const span =
    !given.start && !given.end
      ? reportWindow(DEFAULT_PERIOD, Math.ceil(Date.now() / HOUR) * HOUR)
      : given;
  const { start, end } = span;
  const measure =
    params?.get("measure") ||
    (params?.get("basic") === "1"
      ? "error_share"
      : lens === "short"
        ? "ended_badly"
        : "resolution_rate");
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
