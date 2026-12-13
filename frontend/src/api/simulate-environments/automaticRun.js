// One decision for polling, the pending row, and navigation after dispatch.
export function automaticRunOutcome(item) {
  const result = item?.job?.metadata?.adaptation_result || {};
  const status = item?.status || {};
  if (result.run) return "started";
  if (status.state === "canceled" || status.stage === "canceled")
    return "cancelled";
  if (
    status.state === "failed" ||
    status.stage === "failed" ||
    status.failure?.message ||
    result.run_failure ||
    result.compose
  )
    return "failed";
  return null;
}
