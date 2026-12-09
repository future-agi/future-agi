function finiteNumber(value) {
  if (typeof value !== "number" && typeof value !== "string") return null;
  if (typeof value === "string" && !value.trim()) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

// A span with its own token counts may already include its children, so use
// its figures as reported. Only tokenless wrappers inherit subtree usage.
// If a span used tokens but has no price, the inherited price is unknown.
export function effectiveUsage(entry) {
  const span = entry?.observation_span || {};
  const prompt = finiteNumber(span.prompt_tokens) ?? 0;
  const completion = finiteNumber(span.completion_tokens) ?? 0;
  const total = finiteNumber(span.total_tokens) || prompt + completion;
  const cost = finiteNumber(span.cost);
  if (total > 0) {
    return { prompt, completion, total, cost, inherited: false };
  }

  const usage = {
    prompt: 0,
    completion: 0,
    total: 0,
    cost: cost ?? 0,
    inherited: false,
  };
  for (const child of entry?.children || []) {
    const part = effectiveUsage(child);
    usage.prompt += part.prompt;
    usage.completion += part.completion;
    usage.total += part.total;
    usage.cost =
      usage.cost === null || part.cost === null ? null : usage.cost + part.cost;
  }
  usage.inherited = usage.total > 0;
  return usage;
}
