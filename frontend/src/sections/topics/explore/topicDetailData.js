import { reportDays } from "./topicsFromInsights";
import { versionCohorts } from "./exploreModel";

const DAY_MS = 86_400_000;
const unixDay = (day) => Date.parse(`${day}T00:00:00Z`);

const FULL_AXIS = { floor: 0, marks: [0, 0.25, 0.5, 0.75, 1] };

// The rate axis: 0-100% by default. A fitted axis starts at the tens below
// the lowest reading (less 5 points), so a 92% → 61% fall fills the chart
// (50-100%); readings near zero keep the full axis.
export function rateAxis(values, fit = false) {
  if (!fit) return FULL_AXIS;
  const finite = values.filter(Number.isFinite);
  if (!finite.length) return FULL_AXIS;
  // Rounded before the floor: (0.85 - 0.05) * 10 is 7.999999999999999, and
  // the server's rates (4 places) often land on such exact values.
  const tens = Number(((Math.min(...finite) - 0.05) * 10).toFixed(6));
  const floor = Math.floor(tens) / 10;
  if (floor < 0.4) return FULL_AXIS;
  // In whole points, so the marks land on 100% exactly.
  const step = 1 - floor > 0.3 ? 10 : 5;
  const marks = [];
  for (let point = Math.round(floor * 100); point <= 100; point += step)
    marks.push(point / 100);
  return { floor, marks };
}

// Reuse the dashboard's prior run only while it is fresh and still readable.
// Never interpret a share delta as a change in resolution or spend.
export function priorCategory(run, topic, state) {
  const prior = state?.data;
  if (
    state?.status !== "success" ||
    state.isInvalidated ||
    state.fetchFailureCount ||
    !(Date.now() - state.dataUpdatedAt < 60000) ||
    !run.project_id ||
    !run.config_id ||
    !prior?.id ||
    prior.id !== run.result?.changes?.previous_run_id ||
    prior.config_id !== run.config_id ||
    prior.project_id !== run.project_id ||
    prior.status !== "completed"
  )
    return null;
  return prior.result?.categories?.find((c) => c.id === topic.id) ?? null;
}

export function detailMarker(topic, run, units = []) {
  const attrs = run.settings?.attributes ?? [];
  if (
    !Array.isArray(attrs) ||
    !attrs.length ||
    !topic.stats?.count ||
    !Array.isArray(units)
  )
    return null;
  const rows = topicRows(topic, run, units);
  if (
    rows.length !== topic.stats.count ||
    rows.some((u) => !u.unit_id) ||
    new Set(rows.map((u) => u.unit_id)).size !== rows.length
  )
    return null;
  const cohorts = versionCohorts(rows, attrs);
  if (!cohorts.length) return null;
  const { date, key, label } = cohorts[1];
  return { date, key, label, cohorts };
}

export function topicRows(topic, run, units = []) {
  const parentOf = new Map(
    (run.result?.categories ?? []).map((c) => [c.id, c.parent_id]),
  );
  return units.filter(
    (u) =>
      u &&
      (topic.level === 2
        ? u.sub_category_id
        : u.category_id || parentOf.get(u.sub_category_id)) === topic.id,
  );
}

// Report totals are authoritative. A partial units read, or old report whose
// units have expired, must not multiply a handful of examples into a rate.
export function detailTrend(topic, run, units = []) {
  const daily = topic.stats?.daily ?? {};
  const days = reportDays(
    run.result?.totals ?? {},
    [topic],
    run.scope,
    run.created_at,
  ).filter((d) => Number.isFinite(unixDay(d)));
  if (!days.length || !Object.keys(daily).length) return [];
  const parentOf = new Map(
    (run.result?.categories ?? []).map((c) => [c.id, c.parent_id]),
  );
  const counts = new Map();
  const seen = new Set();
  units.forEach((unit) => {
    if (!unit?.unit_id || seen.has(unit.unit_id)) return;
    const id =
      topic.level === 2
        ? unit.sub_category_id
        : unit.category_id || parentOf.get(unit.sub_category_id);
    if (id !== topic.id) return;
    seen.add(unit.unit_id);
    const date = String(unit.time ?? "").slice(0, 10);
    const row = counts.get(date) ?? { count: 0, resolved: 0, rated: 0 };
    row.count += 1;
    if (unit.facets?.outcome === "resolved") row.resolved += 1;
    if (unit.facets?.outcome) row.rated += 1;
    counts.set(date, row);
  });
  // Preserve equal spacing through quiet days. Bound work even for an
  // unexpectedly long or malformed report scope.
  const end = unixDay(days.at(-1));
  const start = Math.max(unixDay(days[0]), end - 89 * DAY_MS);
  const series = [];
  for (let t = start; t <= end; t += DAY_MS) {
    const day = new Date(t).toISOString().slice(0, 10);
    const sessions = daily[day] ?? 0;
    const row = counts.get(day);
    series.push({
      day,
      sessions,
      resolution:
        sessions && row?.count === sessions && row.rated === sessions
          ? row.resolved / sessions
          : null,
    });
  }
  return series;
}
