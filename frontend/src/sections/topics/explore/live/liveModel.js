import { paths } from "src/routes/paths";
import { csvCell } from "../topicsCsv";
import { defaultMeasureId } from "../measures";

export const PERIODS = [
  { id: "7", label: "Past 7D" },
  { id: "14", label: "Past 14D" },
  { id: "30", label: "Past 30D" },
  { id: "1", label: "Past 24h" },
];
export const BASELINES = [
  { id: "prev7", label: "Previous 7 days" },
  { id: "prev30", label: "Previous 30 days" },
  { id: "none", label: "Off" },
];
export const DIAGNOSTICS = [
  { id: "moved", label: "What moved" },
  { id: "trends", label: "Trends" },
  { id: "hurt", label: "Hardest hit" },
  { id: "evals", label: "Evals vs users" },
  { id: "fixfirst", label: "Fix first" },
  { id: "silent", label: "Silent failures" },
  { id: "spend", label: "Spend" },
];
export const DEFAULT_SORT = { id: "sessions", label: "Most sessions" };
export const LIVE_SORTS = [
  DEFAULT_SORT,
  { id: "change", label: "Largest change" },
  { id: "measure", label: "By measure" },
  { id: "name", label: "Name A–Z" },
];
export function reportWindow(days, end) {
  const span = Number(PERIODS.find((p) => p.id === days)?.id ?? "7");
  return {
    start: new Date(end - span * 86400000).toISOString(),
    end: new Date(end).toISOString(),
  };
}
export function liveLenses(config) {
  return (config.lenses ?? [])
    .filter((l) => l?.id && l.enabled !== false && !l.map_only)
    .map((l) => ({
      ...l,
      label: l.name || l.id,
      name: l.name || l.id,
      count: config.topics_per_lens?.[l.id] ?? null,
    }));
}
// Basic reads have evidence of execution failures and telemetry. They
// cannot report resolution, user sentiment, or conversational signals.
export const supportedInBasic = (id) =>
  [
    "error_share",
    "cost_per_session",
    "latency_p50",
    "latency_p95",
    "thumbs_down_rate",
  ].includes(id) ||
  id?.startsWith("attr:") ||
  id?.startsWith("eval:");
export function measureChoices(catalog, fallback, basic = false) {
  const options = (catalog?.groups ?? []).flatMap((group) => group.items ?? []);
  if (fallback?.id && !options.some((option) => option.id === fallback.id))
    return [fallback, ...options];
  return basic ? options.filter(({ id }) => supportedInBasic(id)) : options;
}
export function scopeParams({
  projectId,
  lens,
  range,
  measure,
  filters,
  compare,
}) {
  return {
    project_id: projectId,
    lens,
    measure: measure || defaultMeasureId(lens),
    ...range,
    filters,
    compare,
  };
}
export function liveTopicPath(scope, topic, action, example) {
  const query = new URLSearchParams({
    source: "live",
    measure: scope.measure,
    start: scope.start,
    end: scope.end,
    compare: scope.compare,
  });
  if (scope.basic) query.set("basic", "1");
  if (scope.cohort) query.set("cohort", scope.cohort);
  if (action) query.set("action", action);
  if (example) query.set("example", example);
  if (Number.isFinite(topic.goal)) query.set("goal", String(topic.goal));
  return `${paths.dashboard.insightsHub.topic(scope.project_id, topic.lens || scope.lens, topic.topic_id || topic.id)}?${query}`;
}

// Join by server identifiers, never by rank. A filtered table can be
// reordered independently of its highlights, breakdown and daily series.
export function liveRows(overview, changes, split, basic = false, days = 14) {
  const cards = new Map((changes?.cards ?? []).map((c) => [c.topic_id, c]));
  const splitRows = new Map((split?.rows ?? []).map((r) => [r.topic_id, r]));
  return (overview?.topics ?? []).map((topic) => {
    const card = cards.get(topic.id);
    const series = card?.series ?? [];
    const aligned =
      card?.value?.unit === overview.measure.unit &&
      ["regression", "mix_changed"].includes(card.kind);
    const day = card?.marker?.at?.slice(0, 10);
    const cells = new Map(
      (splitRows.get(topic.id)?.cells ?? []).map((c) => [c.v, c]),
    );
    return {
      ...topic,
      basic,
      outcomes: basic ? null : topic.outcomes,
      chips: topic.chips ?? [],
      sparkline: (topic.sparkline ?? []).slice(-days),
      daily: aligned ? series : [],
      marker:
        day && aligned
          ? { date: day, label: card.marker.name, release: true }
          : null,
      goal: aligned ? card.goal : null,
      why: topic.why ?? card?.why ?? null,
      headline: aligned ? card.title : topic.name,
      comparison: overview.compare?.label ?? null,
      facts: { cost: { per_session: topic.cost?.per_session_usd } },
      cells: (split?.values ?? []).map(({ v }) => {
        const cell = cells.get(v);
        return cell
          ? {
              n: cell.sessions,
              value: cell.too_few ? null : cell.value,
              tooFew: cell.too_few,
            }
          : null;
      }),
    };
  });
}
export function rankedHighlights(rows, payload, measureId) {
  // A silent/basic read has no resolution outcome. Rank by measured errors
  // affecting users, even when every subject is new on the first pass.
  if (measureId === "error_share" && rows[0]?.basic) {
    const count = (t) => Math.round((t.measure?.value ?? 0) * t.sessions);
    return [...rows]
      .filter((t) => t.sessions > 0)
      .sort((a, b) => count(b) - count(a) || b.sessions - a.sessions)
      .slice(0, 3);
  }
  const cards = [...(payload?.cards ?? [])].sort(
    (a, b) =>
      Number(b.id === payload.hero_id) - Number(a.id === payload.hero_id),
  );
  const byId = new Map(rows.map((t) => [t.id, t]));
  const shown = [];
  for (const card of cards) {
    const topic = byId.get(card.topic_id);
    if (topic && topic.sessions > 0) shown.push(topic);
    byId.delete(card.topic_id);
    if (shown.length === 3) break;
  }
  return shown;
}
export function liveCsv(model, rows, scope) {
  const { measure, splits = [] } = model;
  const suffix = { pct: " %", usd: " USD", ms: " ms" }[measure.unit] ?? "";
  const value = (v) =>
    Number.isFinite(v)
      ? measure.unit === "pct"
        ? Math.round(v * 10000) / 100
        : v
      : null;
  const columns = [
    "Topic",
    model.unit_label?.many ?? "Sessions",
    "Share %",
    measure.label + suffix,
    "Previous" + suffix,
    "Change" + (measure.unit === "pct" ? " pp" : suffix),
    ...splits.map((s) => s + suffix),
  ];
  return [
    [
      `Live Topics · ${scope.start} – ${scope.end} · ${scope.compare} · ${scope.filters.length} filters`,
    ],
    columns,
    ...rows.map((t) => [
      t.name,
      t.sessions,
      Number.isFinite(t.share) ? Math.round(t.share * 10000) / 100 : null,
      value(t.measure.value),
      value(t.measure.previous),
      value(t.measure.delta),
      ...t.cells.map((c) => value(c?.value)),
    ]),
  ]
    .map((row) => row.map(csvCell).join(","))
    .join("\n");
}
