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
      // Read from the server's live tables, not from a saved report.
      live: true,
      basic,
      outcomes: basic ? null : topic.outcomes,
      chips: topic.chips ?? [],
      // What the server's change card says about this topic, if it has one:
      // the kind of change, its one chip, its action and its explanation.
      kind: card?.kind ?? null,
      chip: card?.chip ?? null,
      action: card?.action ?? null,
      tooltip: card?.tooltip || null,
      filteredNote: card?.filtered_note || null,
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
  // The server's cards are still loading. Returning no lead keeps the page
  // from showing a guessed lead that swaps when the cards arrive. A failed
  // read (null) still falls back to the topics themselves.
  if (payload === undefined) return null;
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

// A change big enough to show as a chip: 5 points or more on a rate, or a
// tenth or more of the value before on any other measure.
export function strongChange(reading, unit) {
  const delta = reading?.delta;
  if (!Number.isFinite(delta) || Math.abs(delta) < 1e-8) return false;
  if (unit === "pct") return Math.abs(delta) >= 0.05 - 1e-9;
  const previous = reading?.previous;
  if (!Number.isFinite(previous)) return false;
  return Math.abs(delta) >= 0.1 * Math.abs(previous || 1) - 1e-12;
}

// A topic that got worse by a change big enough to show. Only these rows keep
// full-strength colours; every other row is drawn calm.
export function worsened(reading, measure) {
  if (measure?.higher_is_better == null) return false;
  if (!strongChange(reading, measure.unit)) return false;
  return measure.higher_is_better ? reading.delta < 0 : reading.delta > 0;
}

// Every chip the server sends, on a topic row or on a change card.
export const CHIP_LABELS = {
  sorting: "Sorting",
  new: "New",
  got_worse: "Got worse",
  no_tool: "No tool",
  silent_failure: "No errors",
  no_errors: "No errors",
  expected_handoff: "Handoff expected",
  costs_most: "Costs the most",
  concentrated: "Concentrated",
  grew: "Grew",
  fewer: "Fewer",
  worth_a_look: "Worth a look",
  from_reports: "From Reports",
  from_review: "From review",
  from_ask: "From Ask",
};
export const CHIP_TIPS = {
  sorting: "Still sorting past sessions into this topic",
  no_tool: "Users ask for it, but the agent has no tool that can do it",
  silent_failure: "Users struggle here and no error is logged",
  no_errors: "Users struggle here and no error is logged",
  expected_handoff: "Handing these to a person is expected",
};

// The chips an item shows: known ones, at most two, leaving out any in
// `hidden` (one that repeats what the item already shows).
export function shownChips(chips, hidden = []) {
  return [...new Set(chips ?? [])]
    .filter((id) => CHIP_LABELS[id] && !hidden.includes(id))
    .slice(0, 2);
}

const COMPACT = new Intl.NumberFormat("en-US", {
  notation: "compact",
  maximumFractionDigits: 1,
});
// "47.9k", "184k", "1.2M": a count short enough for a table column.
export const compactCount = (value) =>
  Number.isFinite(value) ? COMPACT.format(value).replace(/K$/, "k") : "–";

// The last day a new topic was seen on, and the days since it first
// appeared, for its card's "N sessions on <day>" and daily bars.
export function newTopicDays(sparkline) {
  const points = (sparkline ?? []).slice(-14);
  const first = points.findIndex((p) => p.value > 0);
  return {
    last: points.at(-1) ?? null,
    days: first < 0 ? [] : points.slice(first),
  };
}

// The text "Copy feature request" puts on the clipboard: the topic, what is
// missing and how many sessions asked for it.
export function featureRequest(topic) {
  return [
    `Feature request: ${topic.name}`,
    topic.tooltip,
    Number.isFinite(topic.sessions)
      ? `${topic.sessions.toLocaleString("en-US")} sessions in this period.`
      : null,
  ]
    .filter(Boolean)
    .join("\n");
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
