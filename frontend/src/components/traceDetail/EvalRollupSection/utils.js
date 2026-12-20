import { passedOfTotal } from "../evalPassWording";

export const matchesEvalSearch = (evalRow, query) => {
  const needle = String(query || "")
    .trim()
    .toLowerCase();
  if (!needle) return true;
  if (
    String(evalRow?.eval_name || "")
      .toLowerCase()
      .includes(needle)
  )
    return true;
  return (evalRow?.spans || []).some((span) =>
    String(span?.span_name || "")
      .toLowerCase()
      .includes(needle),
  );
};

const passCount = (aggregate) => {
  if (!aggregate || typeof aggregate !== "object") return null;
  const passed = Number(aggregate.pass) || 0;
  const failed = Number(aggregate.fail) || 0;
  return passed + failed > 0
    ? { passed, failed, total: passed + failed }
    : null;
};

export const summaryText = (aggregate) => {
  if (typeof aggregate === "number" && Number.isFinite(aggregate)) {
    return `${aggregate}%`;
  }
  const count = passCount(aggregate);
  return count ? passedOfTotal(count.passed, count.total) : null;
};

// The span disclosure describes the combined pass count of its latest
// results. If any card shows a different kind of result, don't name an N/M.
export const latestPassCount = (rollup) => {
  let passed = 0;
  let total = 0;
  for (const evalRow of rollup?.evals || []) {
    const count = passCount(evalRow.aggregate);
    if (!count) return null;
    passed += count.passed;
    total += count.total;
  }
  return total ? { passed, total } : null;
};

const failedValues = new Set(["fail", "failed", "false"]);
export const uncountedStatuses = new Set([
  "errored",
  "pending",
  "running",
  "skipped",
]);

// Explain the same aggregate as the card's chip. Names are illustrative:
// some responses lack a span name, and long lists shouldn't fill the card.
export const countReason = (evalRow) => {
  const count = passCount(evalRow.aggregate);
  if (!count) return null;
  const failing = (evalRow.spans || [])
    .filter(
      (span) =>
        !span.error &&
        !uncountedStatuses.has(span.status) &&
        (typeof span.value === "string" || typeof span.value === "boolean") &&
        failedValues.has(String(span.value).trim().toLowerCase()),
    )
    .map((span) => span.span_name || span.span_id)
    .filter(Boolean)
    .slice(0, count.failed);
  return {
    ...count,
    failedOn: failing.slice(0, 2),
    moreFailed: Math.max(failing.length - 2, 0),
  };
};

export const hasScorableAggregate = (aggregate) =>
  Boolean(
    aggregate &&
      typeof aggregate === "object" &&
      (Number(aggregate.pass) > 0 || Number(aggregate.fail) > 0),
  );
