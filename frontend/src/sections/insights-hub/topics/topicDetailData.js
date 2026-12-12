import { reportDays } from "./topicsFromInsights";

const DAY_MS = 86_400_000;
const unixDay = (day) => Date.parse(`${day}T00:00:00Z`);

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
