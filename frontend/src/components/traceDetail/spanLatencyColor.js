// Product rule for this tree: a span under 500 ms is never flagged as slow;
// at that scale the ratio is noise.
export const MIN_HIGHLIGHT_LATENCY_MS = 500;

export function getSpanLatencyColor({
  latency,
  rootLatency,
  isRoot,
  hasError,
  neutralLatency,
}) {
  if (neutralLatency) return "text.disabled";
  // The root is always 100% of its own latency, so colour it by status instead.
  if (isRoot) return hasError ? "accent.fail" : "text.disabled";
  if (!rootLatency || !latency || latency < MIN_HIGHLIGHT_LATENCY_MS)
    return "text.disabled";
  const ratio = latency / rootLatency;
  if (ratio >= 0.75) return "accent.fail";
  if (ratio >= 0.5) return "status.warning.fg";
  return "text.disabled";
}
