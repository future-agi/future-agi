import { paths } from "src/routes/paths";

// Alerts on an Insights topic are listed here with every other alert, but
// they are judged from what Insights read of the sessions: the topic's own
// page draws them, and its Track step changes them. Neither the graph read
// nor the rule form of this page knows them.

const TOPIC_METRICS = new Set(["topic_measure", "topic_volume", "topic_new"]);
// What the topic page's Track step can change (its `ourAlert`).
const TRACKED = new Set(["resolution_rate", "error_share"]);
const LEVEL_KINDS = new Set(["measure_below", "measure_above"]);

/**
 * Where an alert on Insights topics lives, or null for any other alert:
 * `{condition, page, edit, label}`. `edit` is null for a condition Track does
 * not set (growth, a drop in points, a new topic).
 */
export function topicAlert(details) {
  if (!TOPIC_METRICS.has(details?.metricType) || !details.project) return null;
  const { kind, lens = "want", measure } = details.filters ?? {};
  const topicId = details.metric;
  const page = topicId
    ? paths.dashboard.insightsHub.topic(details.project, lens, topicId)
    : paths.dashboard.insightsHub.overview(details.project);
  const tracked =
    topicId &&
    (kind === "volume_below" ||
      (LEVEL_KINDS.has(kind) && TRACKED.has(measure)));
  // A topic can have several alerts: Track opens the one that is named.
  const track = new URLSearchParams({ action: "watch", alert: details.id });
  return {
    // The server names it in words: "Topic · Refunds · back above 90%".
    condition: String(details.name ?? "").replace(/^Topic · /, ""),
    page,
    edit: tracked ? `${page}?${track}` : null,
    label: topicId ? "Open topic" : "Open Topics",
  };
}
