// One wording for an eval pass count across the trace drawer, matching the
// Tree: "2 of 2 passed".
export const passedOfTotal = (passed, total) => `${passed} of ${total} passed`;

// Evals tab header wording: one form everywhere ("N of M passed"), plus
// " · K skipped" and/or " · K pending" (and remaining non-verdict rows) when
// present so every shown row is accounted for.
export const evalSummaryLabel = ({
  pass = 0,
  total = 0,
  skipped = 0,
  pending = 0,
  withoutVerdict = 0,
}) => {
  const parts = [];
  if (total > 0) parts.push(passedOfTotal(pass, total));
  if (skipped > 0) parts.push(`${skipped} skipped`);
  if (pending > 0) parts.push(`${pending} pending`);
  if (withoutVerdict > 0) parts.push(`${withoutVerdict} without a verdict`);
  return parts.join(" · ");
};
