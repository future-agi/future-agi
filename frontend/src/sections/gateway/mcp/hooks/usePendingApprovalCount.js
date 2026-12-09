import { useApprovals } from "../approvals/useApprovals";

// A request an admin can still decide: the server says pending and its
// expiry has not passed (the Approvals tab's own rule for a decidable card).
export function isPendingApproval(row, now = Date.now()) {
  return row?.status === "pending" && Date.parse(row?.expires_at) > now;
}

export function pendingApprovalCount(rows, now = Date.now()) {
  return Array.isArray(rows)
    ? rows.filter((row) => isPendingApproval(row, now)).length
    : 0;
}

// How many approvals wait for a decision, for the Approvals tab's label. It
// reads the Approvals tab's own query (same key, same route), so a decision
// made on that tab refreshes the count too. Zero while approvals are off or
// the list cannot be read.
export function usePendingApprovalCount(gatewayId, enabled) {
  const query = useApprovals(gatewayId, enabled === true);
  if (enabled !== true || query.isError) return 0;
  return pendingApprovalCount(query.data);
}
