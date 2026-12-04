/* Cost questions in a run's Insights ask box — answered from metering. */
export const COST_TOP_Q = "Which scenarios cost the most?";
export const costCompareQ = (cost, prev) =>
  prev
    ? `Why did this run cost ${cost.used >= prev.credits ? "more" : "less"} than Run ${prev.run.ordinal}?`
    : null;

/* A typed question about spend is answered from metering too. */
export const costTopicOf = (q, prev) => {
  if (q === COST_TOP_Q) return "top";
  if (!/cost|credit|spend|charg|expensive|bill/i.test(q)) return null;
  return prev && /than|compare|previous|last run|run \d+/i.test(q)
    ? "compare"
    : "top";
};
