import { isMutedCategory } from "src/sections/projects/Insights/insightsDistribution";
import { measureFor, measureHeader } from "./measures";
import { reportDays, sampleOf } from "./topicsFromInsights";

// The Topics overview rebuilt from a report run's analysed sessions, so a
// subset of them (sessions matching a filter) gets every number again. Each
// number is counted the way the report counts its own stats.

// Six outcomes to four. "unclear", or no outcome at all, is the unfilled end
// of a bar.
export const OUTCOME_OF = {
  resolved: "resolved",
  partially_resolved: "partial",
  escalated: "escalated",
  unresolved: "unresolved",
  abandoned: "unresolved",
};

const noOutcomes = () => ({
  resolved: 0,
  partial: 0,
  escalated: 0,
  unresolved: 0,
});

/** Six-way outcome counts as the four, or null when there are none. */
export function outcomesFromCounts(counts) {
  if (!Object.keys(counts ?? {}).length) return null;
  const out = noOutcomes();
  Object.entries(counts).forEach(([key, count]) => {
    if (OUTCOME_OF[key]) out[OUTCOME_OF[key]] += count || 0;
  });
  return out;
}

/**
 * The q-th quantile of ascending values, interpolating between the two
 * nearest ranks (so q = 0.5 is the median the report gives). Null when empty.
 */
export function quantile(sorted, q) {
  if (!sorted.length) return null;
  const at = (sorted.length - 1) * q;
  const low = Math.floor(at);
  const high = Math.ceil(at);
  return sorted[low] + (sorted[high] - sorted[low]) * (at - low);
}

// A missing or zero reading is no reading.
const readings = (values) =>
  values.map(Number).filter((v) => Number.isFinite(v) && v !== 0);

const bandOf = (score) =>
  score <= 2 ? "negative" : score >= 4 ? "positive" : "neutral";

function sentimentOf(units) {
  const scores = readings(units.map((u) => u.facets?.sentiment));
  if (!scores.length) return null;
  const bands = { negative: 0, neutral: 0, positive: 0 };
  scores.forEach((score) => {
    bands[bandOf(score)] += 1;
  });
  const sum = scores.reduce((a, b) => a + b, 0);
  return { avg: sum / scores.length, rated: scores.length, ...bands };
}

// The report's attributes: yes/no ones as a rate, numbers as a mean, text as
// its five most common values. Units with no answer are left out.
function attributesOf(units, attributes) {
  const out = {};
  attributes.forEach(({ key, type }) => {
    const values = units
      .map((u) => u.facets?.attributes?.[key])
      .filter((v) => v !== undefined && v !== null);
    if (!key || !values.length) return;
    if (type === "boolean") {
      const yes = values.filter(Boolean).length;
      out[key] = { type, rate: yes / values.length, n: values.length };
    } else if (type === "number") {
      const sum = values.reduce((a, b) => a + Number(b), 0);
      out[key] = { type, mean: sum / values.length, n: values.length };
    } else {
      const counts = new Map();
      values.forEach((v) => counts.set(v, (counts.get(v) ?? 0) + 1));
      const top = [...counts]
        .sort((a, b) => b[1] - a[1])
        .slice(0, 5)
        .map(([value, count]) => ({ value, count }));
      out[key] = { type: "string", top, n: values.length };
    }
  });
  return out;
}

function dailyOf(units, withOutcomes) {
  const days = new Map();
  units.forEach((u) => {
    // The date as the report writes it (UTC), not the browser's day.
    const date = String(u.time ?? "").slice(0, 10);
    if (!date) return;
    const day = days.get(date) ?? { date, sessions: 0, resolved: 0 };
    day.sessions += 1;
    if (u.facets?.outcome === "resolved") day.resolved += 1;
    days.set(date, day);
  });
  return [...days.values()]
    .sort((a, b) => a.date.localeCompare(b.date))
    .map((day) => ({
      date: day.date,
      sessions: day.sessions,
      resolution: withOutcomes ? day.resolved / day.sessions : null,
    }));
}

/**
 * What a group of analysed sessions adds up to. `withOutcomes` is false when
 * the report records no outcome, so bars show share only.
 */
export function unitFacts(
  units,
  { withOutcomes = true, attributes = [] } = {},
) {
  const sessions = units.length;
  const per = (count) => (sessions ? count / sessions : null);
  let outcomes = null;
  if (withOutcomes) {
    outcomes = noOutcomes();
    units.forEach((u) => {
      const key = OUTCOME_OF[u.facets?.outcome];
      if (key) outcomes[key] += 1;
    });
  }
  const latencies = readings(units.map((u) => u.metrics?.latency_ms));
  latencies.sort((a, b) => a - b);
  const cost = units.reduce(
    (sum, u) => sum + (Number(u.metrics?.cost) || 0),
    0,
  );
  return {
    sessions,
    users: new Set(units.map((u) => u.user_id).filter(Boolean)).size,
    outcomes,
    error_share: per(units.filter((u) => Number(u.metrics?.errors) > 0).length),
    failure_share: per(units.filter((u) => u.facets?.failure_present).length),
    cost: { total: cost, per_session: per(cost) },
    latency: { p50: quantile(latencies, 0.5), p95: quantile(latencies, 0.95) },
    sentiment: sentimentOf(units),
    daily: dailyOf(units, withOutcomes),
    attributes: attributesOf(units, attributes),
  };
}

const newIds = (run) =>
  new Set(
    (run.result?.changes?.categories ?? [])
      .filter((c) => c.is_new)
      .map((c) => c.category_id),
  );

const bySessions = (a, b) => b.sessions - a.sessions;

function groupBy(units, keyOf) {
  const groups = new Map();
  units.forEach((u) => {
    const key = keyOf(u);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(u);
  });
  return groups;
}

// A topic's sessions on each of the report's days, a quiet day as 0, as
// topicsOverview draws them. A topic with no sessions keeps an empty series.
function sparklineOf(daily, days) {
  if (!daily.length) return [];
  const sessions = new Map(daily.map((d) => [d.date, d.sessions]));
  return days.map((date) => ({ date, value: sessions.get(date) ?? 0 }));
}

function toTopic(category, members, context) {
  const { total, measure, fresh, days, ...options } = context;
  const facts = unitFacts(members, options);
  return {
    id: category.id,
    name: category.name,
    parent_id: category.parent_id ?? null,
    level: category.level,
    status: category.status ?? "active",
    origin: "discovered",
    sessions: facts.sessions,
    share: total ? facts.sessions / total : 0,
    outcomes: facts.outcomes,
    sentiment: facts.sentiment,
    measure: {
      value: measure.value(facts),
      previous: null,
      delta: null,
      q: null,
    },
    sparkline: sparklineOf(facts.daily, days),
    chips: fresh.has(category.id) ? ["new"] : [],
    has_children: Boolean(category.has_children),
    facts,
  };
}

/**
 * One lens's overview from a finished run's analysed sessions, in the shape
 * of topicsOverview (topicsFromInsights.js), with each topic's `facts` and
 * its sub-topics as `children`.
 *
 * `unitIds` narrows it to those sessions: shares are then of the matched
 * sessions, topics with none are left out, and `subset` says how many of the
 * run's sessions matched. The sample stays the run's.
 */
export function topicsFromUnits(
  lensId,
  config,
  run,
  units = [],
  { unitIds = null, measureId = null } = {},
) {
  const measure = measureFor(lensId, measureId, run);
  const wanted = unitIds ? new Set([...unitIds].map(String)) : null;
  const picked = wanted
    ? units.filter((u) => wanted.has(String(u.unit_id)))
    : units;
  const categories = run.result?.categories ?? [];
  const shown = categories.filter((c) => c.level === 1 && !isMutedCategory(c));
  const context = {
    total: picked.length,
    measure,
    fresh: newIds(run),
    // Read on every session of the run, so a filter cannot turn the bars to
    // share only.
    withOutcomes: units.some((u) => u.facets?.outcome),
    attributes: run.settings?.attributes ?? [],
    // The report's own days, so trends match its overview under any filter.
    days: reportDays(
      run.result?.totals ?? {},
      shown,
      run.scope,
      run.created_at,
    ),
  };
  const parentOf = new Map(categories.map((c) => [c.id, c.parent_id]));
  const topOf = (u) => u.category_id || parentOf.get(u.sub_category_id) || null;
  const tops = groupBy(picked, topOf);
  const subs = groupBy(picked, (u) => u.sub_category_id ?? null);
  const kept = (topic) => !wanted || topic.sessions > 0;

  const shownIds = new Set(shown.map((c) => c.id));
  const childrenByParent = groupBy(
    categories.filter((c) => c.level === 2 && !isMutedCategory(c)),
    (c) => c.parent_id,
  );
  const topics = shown
    .map((category) => ({
      ...toTopic(category, tops.get(category.id) ?? [], context),
      children: (childrenByParent.get(category.id) ?? [])
        .map((c) => toTopic(c, subs.get(c.id) ?? [], context))
        .filter(kept)
        .sort(bySessions),
    }))
    .filter(kept)
    .sort(bySessions);
  const facts = unitFacts(picked, context);
  return {
    lens: lensId,
    taxonomy_version: null,
    source: "insights_report",
    sample: sampleOf(config, run),
    measure: measureHeader(measure),
    subset: wanted ? { matched: picked.length, total: units.length } : null,
    topics,
    other: { sessions: picked.filter((u) => !shownIds.has(topOf(u))).length },
    totals: {
      sessions: picked.length,
      measure: { value: measure.value(facts) },
      facts,
    },
  };
}
