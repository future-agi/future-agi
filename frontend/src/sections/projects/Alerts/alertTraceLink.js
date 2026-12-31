import { paths } from "src/routes/paths";
import { formatDate } from "src/utils/report-utils";
import { OBSERVE_LINK_FILTER_PARAM } from "src/sections/projects/LLMTracing/common";

import { isTopicAlert } from "./common";
import { monitorFiltersToTraceRows } from "./monitorFiltersToTraceRows";

// What the topic page's alert editor can change: a level of the topic's own
// rate. For any other topic alert it would add a second one.
const EDITABLE_KINDS = ["measure_below", "measure_above"];
const EDITABLE_MEASURES = ["resolution_rate", "error_share"];

export const topicAlertIsEditable = ({ metric, filters } = {}) =>
  Boolean(metric) &&
  EDITABLE_KINDS.includes(filters?.kind) &&
  EDITABLE_MEASURES.includes(filters?.measure);

// The page of the topic an alert watches (`metric` is the topic's id), or the
// project's topics for an alert that watches all of them.
export const topicAlertLink = ({ project, metric, filters }, query = {}) => {
  const hub = paths.dashboard.insightsHub;
  const lens = filters?.lens || "want";
  if (!metric) {
    return `${hub.overview(project)}?${new URLSearchParams({ lens })}`;
  }
  const params = new URLSearchParams({
    source: "live",
    ...(filters?.measure && { measure: filters.measure }),
    ...query,
  });
  return `${hub.topic(project, lens, metric)}?${params}`;
};

// The topic page shows ranges of up to three months; the fires of an old alert
// can span more, and then the page opens on its own range.
const TOPIC_RANGE_MS = 90 * 24 * 60 * 60 * 1000;

const topicRange = (windowStart, windowEnd) => {
  const start = Date.parse(windowStart);
  const end = Date.parse(windowEnd);
  return start < end && end - start <= TOPIC_RANGE_MS
    ? {
        start: new Date(start).toISOString(),
        end: new Date(end).toISOString(),
      }
    : {};
};

// Deep-link from a fired alert issue to the traces behind it. The trace list
// hydrates both params on mount, so everything the user needs to see travels in
// the URL and the link stays shareable.
//
// The window is written in local time because that is what the date picker
// round-trips (see sections/projects/dateRangeDefaults.js); the log carries UTC
// ISO, so it goes through Date rather than string slicing, which would shift the
// range by the viewer's offset.
export const buildAlertTraceLink = ({
  projectId,
  windowStart,
  windowEnd,
  monitorFilters,
  metricType,
  metric,
}) => {
  if (!projectId) return null;

  // The trace list has no topic filter: it would show every trace of the
  // project. The topic page lists the topic's own conversations.
  if (metric && isTopicAlert({ metricType })) {
    return topicAlertLink(
      { project: projectId, metric, filters: monitorFilters },
      topicRange(windowStart, windowEnd),
    );
  }

  const params = new URLSearchParams({ tab: "traces", selectedTab: "trace" });

  if (windowStart && windowEnd) {
    params.set(
      "primaryTraceDateFilter",
      JSON.stringify({
        dateFilter: [
          formatDate(new Date(windowStart)),
          formatDate(new Date(windowEnd)),
        ],
        dateOption: "Custom",
      }),
    );
  }

  const filterRows = monitorFiltersToTraceRows(monitorFilters, { metricType });
  if (filterRows.length > 0) {
    params.set(OBSERVE_LINK_FILTER_PARAM, JSON.stringify(filterRows));
  }

  return `/dashboard/observe/${projectId}/llm-tracing?${params.toString()}`;
};
