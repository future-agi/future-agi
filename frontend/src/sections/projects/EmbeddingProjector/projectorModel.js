import { OBSERVE_LINK_FILTER_PARAM } from "src/sections/projects/LLMTracing/common";
import { formatDate } from "src/utils/report-utils";
import { GRID_LINK_MAX } from "src/sections/projects/LLMTracing/InstantEval/page/askLinks";

// The projector's points: {trace_id, x, y, cluster_id, has_issues,
// eval_score}, with x and y already scaled to [-1, 1] by the server.

export const POLL_MS = 3000;
export const MAX_POLLS = 100;
// eslint-disable-next-line no-restricted-syntax
export const ISSUE_COLOR = "#D6336C";
export const CLUSTER_PALETTE = [
  // eslint-disable-next-line no-restricted-syntax
  "#7857FC",
  // eslint-disable-next-line no-restricted-syntax
  "#E9690C",
  // eslint-disable-next-line no-restricted-syntax
  "#348AEF",
  // eslint-disable-next-line no-restricted-syntax
  "#00A251",
  // eslint-disable-next-line no-restricted-syntax
  "#A0522D",
  // eslint-disable-next-line no-restricted-syntax
  "#9C6B00",
  // eslint-disable-next-line no-restricted-syntax
  "#0B8A8A",
];

/** react-query refetchInterval: poll while a build is pending, or while a
 * stale projection is being rebuilt, up to MAX_POLLS fetches. */
export function projectionPollInterval(query) {
  const data = query.state.data;
  if (!isWaiting(data)) return false;
  return (query.state.dataUpdateCount ?? 0) >= MAX_POLLS ? false : POLL_MS;
}

// A build is queued or running: "busy" and "failed" have none, so they are
// final until the user reloads.
function isWaiting(data) {
  return data?.status === "pending" || data?.stale === true;
}

/** True once polling has given up on a build that was still running, so the
 * UI can say so instead of showing "Computing…" for ever. */
export function pollsExhausted(data, updateCount) {
  return isWaiting(data) && (updateCount ?? 0) >= MAX_POLLS;
}

export const COLOR_MODES = [
  { value: "cluster", label: "Cluster" },
  { value: "eval", label: "Eval score" },
];

/** Trace ids of the points inside a box drawn in data coordinates. */
export function pointsInBox(points, box) {
  const [xa, xb] = [Math.min(box.x0, box.x1), Math.max(box.x0, box.x1)];
  const [ya, yb] = [Math.min(box.y0, box.y1), Math.max(box.y0, box.y1)];
  return points
    .filter((p) => p.x >= xa && p.x <= xb && p.y >= ya && p.y <= yb)
    .map((p) => p.trace_id);
}

/** The legend entry a point is coloured by. */
export function colorKeyOf(point, mode) {
  if (mode === "eval") {
    const score = point.eval_score;
    if (score == null) return "No eval score";
    if (score >= 0.7) return "Score ≥ 0.7";
    if (score >= 0.4) return "Score 0.4–0.7";
    return "Score < 0.4";
  }
  if (point.cluster_id) return point.cluster_id;
  return point.has_issues ? "Unclustered, has issues" : "Unclustered";
}

const DAY_MS = 24 * 3600 * 1000;
// The server caps a window at 90 days, and a trace is embedded after it ran.
const TRACE_LOOKBACK_DAYS = 90;

/** The Traces list filtered to the selected ids, or null when none are
 * selected or there are more than one link can carry. The plotted window is
 * embed time, not trace time, and the list falls back to its default date
 * range, so the link carries a deliberately wide one: from 90 days before the
 * window's start to its end (or to now when no window is given). */
export function selectionLink(projectId, traceIds, { start, end } = {}) {
  if (!traceIds?.length || traceIds.length > GRID_LINK_MAX) return null;
  const to = end ? new Date(end) : new Date();
  const from = new Date(
    (start ? new Date(start) : to).getTime() - TRACE_LOOKBACK_DAYS * DAY_MS,
  );
  const params = new URLSearchParams({ tab: "traces", selectedTab: "trace" });
  params.set(
    "primaryTraceDateFilter",
    JSON.stringify({
      dateFilter: [formatDate(from), formatDate(to)],
      dateOption: "Custom",
    }),
  );
  params.set(
    OBSERVE_LINK_FILTER_PARAM,
    JSON.stringify([
      {
        column_id: "trace_id",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: traceIds,
        },
      },
    ]),
  );
  return `/dashboard/observe/${projectId}/llm-tracing?${params.toString()}`;
}

const HOUR_MS = 3600 * 1000;

/** The last `days` days, ending at the next whole hour so the server's
 * per-window cache is shared across reloads within the hour. */
export function lastDaysWindow(days, now = Date.now()) {
  const end = Math.ceil(now / HOUR_MS) * HOUR_MS;
  return {
    start: new Date(end - days * 24 * HOUR_MS).toISOString(),
    end: new Date(end).toISOString(),
  };
}
