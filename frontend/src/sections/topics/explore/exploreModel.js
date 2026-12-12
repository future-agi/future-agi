import { FLOOR_SESSIONS } from "./api/splitApi";
import {
  formatCost,
  formatCount,
  formatLatency,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { compareOverview, factsFromStats } from "./compare";
import { measureFor, measureHeader, measuresFor } from "./measures";
import { topicsFromUnits, unitFacts } from "./topicsFromUnits";

export const VIEWS = [
  { id: "bars", label: "Outcome bars" },
  { id: "time", label: "Over time" },
  { id: "matrix", label: "Heatmap" },
  { id: "map", label: "Map" },
  { id: "table", label: "Table" },
];

export function metric(value, unit) {
  if (!Number.isFinite(value)) return "–";
  if (unit === "pct") return formatPercent(value);
  if (unit === "ms") return formatLatency(value);
  if (unit === "usd") return formatCost(value);
  if (unit === "count") return formatCount(value);
  return Number(value.toFixed(2)).toLocaleString("en-US");
}

export function deltaText(value, unit) {
  const magnitude = Math.abs(value);
  const formatted =
    unit === "pct"
      ? `${Number((magnitude * 100).toFixed(1)) || "<0.1"} pp`
      : metric(magnitude, unit);
  return `${value < 0 ? "↓" : "↑"} ${formatted}`;
}

const labelDay = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
export const shortDay = (day) =>
  Number.isFinite(Date.parse(day)) ? labelDay.format(new Date(day)) : "–";

const dateOf = (row) => row.time?.slice(0, 10);
const DAY = 86400000;

// Always anchor relative dates at the end of the saved report, not today.
export function withinWindow(units, days, end, matches) {
  const until = Date.parse(end);
  const from = until - (days - 1) * DAY;
  const ids = matches && new Set(matches);
  return units.filter((row) => {
    if (ids && !ids.has(row.unit_id)) return false;
    if (!days) return true;
    const time = Date.parse(dateOf(row));
    return time >= from && time <= until;
  });
}

export function dimensions(run, units) {
  const list = [
    { id: "outcome", label: "Outcome", value: (u) => u.facets?.outcome },
    {
      id: "sentiment",
      label: "Sentiment",
      value: (u) => {
        const s = u.facets?.sentiment;
        return !s
          ? null
          : s <= 2
            ? "Negative"
            : s >= 4
              ? "Positive"
              : "Neutral";
      },
    },
    {
      id: "errors",
      label: "Errors",
      value: (u) =>
        u.metrics?.errors == null
          ? null
          : u.metrics.errors > 0
            ? "Error"
            : "No errors",
    },
    ...(run.settings?.attributes || [])
      .filter((a) => a?.key)
      .map(({ key }, i) => ({
        id: `attribute-${i}`,
        label: key.replaceAll("_", " "),
        value: (u) => u.facets?.attributes?.[key],
      })),
  ];
  return list.filter((field) => units.some((u) => field.value(u) != null));
}

const groupBy = (items, keyOf) => {
  const groups = new Map();
  for (const item of items) {
    const key = keyOf(item);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  }
  return groups;
};

// Bound the number of rendered columns, keeping counts for the long tail.
export function splitGroups(units, field) {
  if (!field) return [];
  const ranked = [...groupBy(units, field.value)].sort(
    (a, b) => b[1].length - a[1].length,
  );
  const top = ranked.slice(0, ranked.length > 6 ? 5 : 6).map(([key, rows]) => ({
    name:
      key == null || key === "" ? "Unknown" : String(key).replaceAll("_", " "),
    rows,
  }));
  if (ranked.length > 6)
    top.push({
      name: "Other",
      rows: ranked.slice(5).flatMap(([, rows]) => rows),
    });
  return top;
}

const measuredFacts = (rows, attrs) =>
  unitFacts(rows, {
    withOutcomes: rows.some((u) => Boolean(u.facets?.outcome)),
    attributes: attrs,
  });

// A version's first appearance in this sample is observable. It is
// not necessarily the deployment time and does not establish causality.
// Bound this preview to a small number of versions and count sessions using
// their recorded version, even when old and new releases overlap.
export function versionCohorts(rows, attributes) {
  const fields = attributes
    .map((a) => a?.key)
    .filter((key) =>
      /^(prompt|model|agent|service)[_ .-]version$|^model$|^code_sha$/i.test(
        key,
      ),
    )
    .sort((a, b) => Number(a === "code_sha") - Number(b === "code_sha"));
  for (const key of fields) {
    const groups = new Map();
    let complete = true;
    for (const row of rows) {
      const raw = row.facets?.attributes?.[key];
      const date = typeof row.time === "string" ? dateOf(row) : null;
      if (
        !(typeof raw === "string" || Number.isFinite(raw)) ||
        !String(raw).trim() ||
        !/^\d{4}-\d{2}-\d{2}$/.test(date) ||
        !Number.isFinite(Date.parse(date))
      ) {
        complete = false;
        break;
      }
      const value = String(raw).trim();
      const group = groups.get(value) ?? {
        value,
        date,
        last: date,
        sessions: 0,
        rated: 0,
        resolved: 0,
      };
      if (date < group.date) group.date = date;
      if (date > group.last) group.last = date;
      group.sessions += 1;
      if (row.facets.outcome) group.rated += 1;
      if (row.facets.outcome === "resolved") group.resolved += 1;
      groups.set(value, group);
      if (groups.size > 3) break;
    }
    if (!complete || groups.size < 2 || groups.size > 3) continue;
    const ordered = [...groups.values()].sort((a, b) =>
      a.date.localeCompare(b.date),
    );
    if (new Set(ordered.map((group) => group.date)).size !== groups.size)
      continue;
    const type = key.split(/[_ .-]/)[0];
    const name = type[0].toUpperCase() + type.slice(1);
    return ordered.map(({ value, date, last, sessions, resolved, rated }) => ({
      key,
      date,
      last,
      sessions,
      label: `${name} ${key === "code_sha" ? value.slice(0, 10) : value}`,
      resolution: rated === sessions ? resolved / sessions : null,
    }));
  }
  return [];
}

export function versionMarker(rows, attributes) {
  const next = versionCohorts(rows, attributes)[1];
  return next ? { date: next.date, label: next.label, key: next.key } : null;
}

// Prefer the saved aggregates. A missing or partial units read may never
// silently shrink the report or change its denominator.
export function exploreData({
  overview,
  config,
  run,
  units,
  measureId,
  subset,
  baseline,
  splitId,
  days = 0,
}) {
  const { lens } = overview;
  const raw = run.result?.categories ?? [];
  const parent = new Map(raw.map((c) => [c.id, c.parent_id]));
  const byTopic = (u) => u.category_id || parent.get(u.sub_category_id);
  const attrs = run.settings?.attributes || [];
  const stats = new Map(raw.map((c) => [c.id, factsFromStats(c.stats)]));
  const whole =
    units && units.length === overview.totals.sessions ? units : null;
  const selected = whole && (subset ?? whole);
  const groups = groupBy(selected ?? [], byTopic);
  const scoped =
    subset && whole
      ? topicsFromUnits(lens, config, run, whole, {
          unitIds: selected.map((u) => u.unit_id),
          measureId,
        })
      : overview;
  const topics = scoped.topics.map((t) => ({
    ...t,
    facts: t.facts ?? stats.get(t.id) ?? {},
  }));
  const extra = new Set(["latency_p95", "negative_share"]);
  if (whole) {
    for (const topic of topics) {
      const rows = groups.get(topic.id) ?? [];
      if (!rows.length || topic.sessions !== rows.length) continue;
      const facts = measuredFacts(rows, attrs);
      topic.facts = {
        ...topic.facts,
        latency: { ...topic.facts.latency, p95: facts.latency.p95 },
        sentiment: facts.sentiment ?? topic.facts.sentiment,
        daily: facts.daily,
      };
    }
  }
  const measures = measuresFor(lens, run).filter((m) =>
    topics.some((t) => Number.isFinite(m.value(t.facts))),
  );
  const measure =
    measures.find((m) => m.id === measureId) ??
    measures.find((m) => m.id === measureFor(lens, null, run).id) ??
    measures[0] ??
    measureFor(lens, null, run);
  const totals = scoped.totals.facts ?? factsFromStats(run.result?.totals);
  const model = compareOverview(
    {
      ...scoped,
      measure: measureHeader(measure),
      topics: topics.map((t) => ({
        ...t,
        measure: { ...t.measure, value: measure.value(t.facts) },
      })),
      totals: { ...scoped.totals, measure: { value: measure.value(totals) } },
    },
    run,
    extra.has(measure.id) ? null : baseline,
  );
  // Apply the floor to the population actually selected by date and
  // Observe filters. A local find only narrows the list of topic names.
  const splitBlocked = Boolean(selected && selected.length < FLOOR_SESSIONS);
  const fields = splitBlocked ? [] : dimensions(run, selected ?? []);
  const field = fields.find((f) => f.id === splitId);
  const splits = splitGroups(selected ?? [], field).map(({ name, rows }) => ({
    name,
    byTopic: groupBy(rows, byTopic),
  }));
  const result = model.topics.map((topic) => {
    const rows = groups.get(topic.id) ?? [];
    const end = Date.parse(topic.sparkline.at(-1)?.date);
    const visible = (day) =>
      !days ||
      (Date.parse(day) >= end - (days - 1) * DAY && Date.parse(day) <= end);
    const sparkline = topic.sparkline.filter((p) => visible(p.date));
    const byDay = groupBy(
      rows.filter((u) => dateOf(u) && visible(dateOf(u))),
      dateOf,
    );
    const daily = [...byDay]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([date, members]) => ({
        date,
        sessions: members.length,
        value: measure.value(measuredFacts(members, attrs)),
      }));
    const cells = splits.map((split) => {
      const members = split.byTopic.get(topic.id);
      return members
        ? {
            n: members.length,
            value: measure.value(measuredFacts(members, attrs)),
          }
        : null;
    });
    return {
      ...topic,
      sparkline,
      daily,
      cells,
      marker: versionMarker(rows, attrs),
    };
  });
  return {
    ...model,
    topics: result,
    measures,
    fields,
    splitBlocked,
    splits: splits.map((s) => s.name),
  };
}

// Deterioration weighted by exposure first. With no comparable readings,
// focus on the largest number of sessions still needing help.
export function highlights(topics, measure) {
  const direction =
    measure.higher_is_better == null ? 0 : measure.higher_is_better ? -1 : 1;
  const loss = (t) =>
    Math.max(0, direction * (t.measure.delta || 0)) * t.sessions;
  const unresolved = (t) =>
    (t.outcomes?.unresolved ?? 0) + (t.outcomes?.escalated ?? 0);
  const ranked = [...topics].sort(
    (a, b) =>
      loss(b) - loss(a) ||
      unresolved(b) - unresolved(a) ||
      b.sessions - a.sessions,
  );
  const lead = ranked[0];
  const rest = ranked.slice(1);
  const newTopic = rest.find((t) => t.chips.includes("new"));
  const other =
    newTopic ?? [...rest].sort((a, b) => b.sessions - a.sessions)[0];
  return [lead, other, rest.find((t) => t !== other)].filter(Boolean);
}
