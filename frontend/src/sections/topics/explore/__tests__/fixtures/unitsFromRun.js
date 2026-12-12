// Analysed sessions for a report run fixture, written out from its sub-topic
// stats only: each sub-topic's outcomes, days, errors, sentiment total and
// yes/no attribute rates are spread over that many sessions. Their sums then
// match the run's topic stats and totals, which the tests check.

const spread = (counts) =>
  Object.entries(counts ?? {}).flatMap(([key, n]) => Array(n).fill(key));

export function unitsFromRun(run) {
  return (run.result?.categories ?? [])
    .filter((c) => c.level === 2)
    .flatMap((sub) => {
      const stats = sub.stats;
      const n = stats.count;
      const outcomes = spread(stats.outcomes);
      const days = spread(stats.daily);
      const errors = Math.round((stats.error_rate ?? 0) * n);
      const feeling = Math.round((stats.sentiment ?? 0) * n);
      const base = Math.floor(feeling / n);
      const yes = Object.fromEntries(
        Object.entries(stats.attributes ?? {}).map(([key, a]) => [
          key,
          Math.round(a.rate * n),
        ]),
      );
      return Array.from({ length: n }, (_, i) => ({
        unit_id: `${sub.id}-${i}`,
        session_id: `${sub.id}-${i}`,
        user_id: `${sub.id}-user-${i % 2}`,
        time: `${days[i]}T12:00:00Z`,
        facets: {
          outcome: outcomes[i],
          sentiment: base + (i < feeling - base * n ? 1 : 0),
          failure_present: true,
          attributes: Object.fromEntries(
            Object.entries(yes).map(([key, count]) => [key, i < count]),
          ),
        },
        metrics: {
          cost: 0,
          turns: 2,
          errors: i < errors ? 1 : 0,
          latency_ms: stats.latency_ms,
        },
        category_id: sub.parent_id,
        sub_category_id: sub.id,
      }));
    });
}
