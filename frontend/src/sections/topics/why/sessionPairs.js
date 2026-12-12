// Saved session reports only. The API has already scoped the run to the
// project. Check the topic, both bucket boundaries and all recorded changes
// before using two different sessions to illustrate a change in resolution.
const outcomes = new Set([
  "resolved",
  "unresolved",
  "escalated",
  "abandoned",
  "partially_resolved",
]);

export function sessionPairs(units, topicId, step) {
  if (!Array.isArray(units) || !topicId || !step.changes?.length) return [];
  const regression = step.kind === "regression" || step.kind === "return";
  const seen = new Set();
  const counts = { before: 0, after: 0 };
  const grouped = new Map();
  for (const row of units) {
    if (row.category_id !== topicId && row.sub_category_id !== topicId)
      continue;
    const at = Date.parse(row.time);
    const side = ["before", "after"].find(
      (key) =>
        at >= Date.parse(step[key].start) && at < Date.parse(step[key].end),
    );
    if (!side) continue;
    if (!row.unit_id || seen.has(row.unit_id)) return [];
    seen.add(row.unit_id);
    counts[side] += 1;
    const excerpt = typeof row.excerpt === "string" && row.excerpt.trim();
    const outcome = row.facets?.outcome;
    const resolved = outcome === "resolved";
    const expectResolved = regression ? side === "before" : side === "after";
    if (!excerpt || !outcomes.has(outcome) || resolved !== expectResolved)
      continue;
    if (
      !step.changes.every(
        ({ key, [side]: version }) =>
          String(row.facets?.attributes?.[key] ?? "") === version.label,
      )
    )
      continue;
    const pair = grouped.get(excerpt) || { excerpt };
    if (!pair[side]) pair[side] = row;
    grouped.set(excerpt, pair);
  }
  if (counts.before !== step.before.n || counts.after !== step.after.n)
    return [];
  return Array.from(grouped.values()).filter(
    ({ before, after }) =>
      before &&
      after &&
      (before.session_id || before.unit_id) !==
        (after.session_id || after.unit_id),
  );
}
