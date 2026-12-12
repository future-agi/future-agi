// Which evaluators of a ci-summary moved against the baseline. Pure.

const count = (value) => (Number.isFinite(value) ? value : 0);

/** The evaluators of a ci-summary that moved, in the order of `metrics`. */
export function movedEvaluators(summary, metrics) {
  const order = (metrics ?? []).map((m) => m.key);
  const names = Object.fromEntries((metrics ?? []).map((m) => [m.key, m.name]));
  const rank = (key) => {
    const at = order.indexOf(key);
    return at < 0 ? order.length : at;
  };
  return Object.entries(summary?.evaluators ?? {})
    .map(([key, value]) => ({
      key,
      name: names[key] || key,
      worse: count(value?.regressed),
      better: count(value?.improved),
    }))
    .filter((e) => e.worse > 0 || e.better > 0)
    .sort((a, b) => rank(a.key) - rank(b.key));
}
