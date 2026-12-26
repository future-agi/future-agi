import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  isCachedMCPRuntimeOff,
  useMCPRuntimeOff,
} from "../hooks/useMCPRuntimeOff";

// Main owns this registry and its generated contract. Never fall back to a
// handwritten URL or call axios with undefined (which would hit the base URL).
export function approvalRoutesReady() {
  return (
    typeof endpoints.gateway.mcpApprovals === "string" &&
    typeof endpoints.gateway.mcpApproval === "function" &&
    typeof endpoints.gateway.mcpApprovalDecision === "function"
  );
}

export function isApprovalRouteMissing(error) {
  const status = error?.statusCode ?? error?.response?.status;
  return status === 404 || status === 501;
}

// How often the list asks again: every 2 seconds while a new request's call
// is still on its way from the gateway (the server says so for at most 30
// seconds after the request), else every 5 seconds. Stop polling when the
// endpoint is not served (404/501).
export function approvalsRefetchInterval(query) {
  if (isApprovalRouteMissing(query?.state?.error)) return false;
  const rows = query?.state?.data;
  return Array.isArray(rows) &&
    rows.some((row) => row?.call?.reason === "awaiting_record")
    ? 2000
    : 5000;
}

const APPROVALS_QUERY = "mcp-approvals";
const approvalsKey = (gatewayId) => [APPROVALS_QUERY, gatewayId];
const acknowledgedKey = (gatewayId) => ["mcp-approval-decisions", gatewayId];
const linkedCaches = new WeakSet();

function linkAcknowledgedDecisionsToList(cache) {
  // The listener follows the query client, not the tab, so it also runs
  // when the inactive list is collected after a tab switch.
  if (linkedCaches.has(cache)) return;
  linkedCaches.add(cache);
  cache.getQueryCache().subscribe(({ type, query }) => {
    if (type !== "removed") return;
    const [name, gatewayId] = query.queryKey;
    if (name === APPROVALS_QUERY) {
      cache.removeQueries({
        queryKey: acknowledgedKey(gatewayId),
        exact: true,
      });
    }
  });
}

export function useApprovals(gatewayId, enabled) {
  const cache = useQueryClient();
  const runtimeOff = useMCPRuntimeOff(gatewayId);
  useEffect(() => linkAcknowledgedDecisionsToList(cache), [cache]);
  // This cache is written by successful POSTs, not by list reads. A stale
  // pending row cannot undo a decision, but a later Used or Expired row can
  // still reflect the normal lifecycle.
  const { data: acknowledged } = useQuery({
    queryKey: acknowledgedKey(gatewayId),
    enabled: false,
    // A paused list fetch can outlive ordinary cache expiry after unmount.
    // Keep acknowledgments until that list itself is removed.
    gcTime: Infinity,
  });
  const list = useQuery({
    queryKey: approvalsKey(gatewayId),
    select: (rows) =>
      rows.map((row) =>
        row.status === "pending" && acknowledged?.has(row.approval_id)
          ? { ...row, ...acknowledged.get(row.approval_id) }
          : row,
      ),
    queryFn: async () => {
      // Manual refetch also respects the existing retained runtime restriction.
      if (!gatewayId || !enabled || isCachedMCPRuntimeOff(cache, gatewayId))
        return [];
      if (!approvalRoutesReady())
        throw new Error("Approval routes are not installed.");
      const { data } = await axios.get(endpoints.gateway.mcpApprovals);
      if (!Array.isArray(data?.result))
        throw new Error("Approval state could not be read.");
      return data.result;
    },
    enabled:
      Boolean(gatewayId) &&
      enabled === true &&
      !runtimeOff &&
      approvalRoutesReady(),
    refetchInterval: approvalsRefetchInterval,
    staleTime: 0,
  });
  return { ...list, acknowledged };
}

export function useApprovalDecision(gatewayId) {
  const cache = useQueryClient();
  const key = acknowledgedKey(gatewayId);
  return useMutation({
    retry: false,
    mutationFn: async ({ approvalId, decision, argsHash }) => {
      if (!gatewayId || isCachedMCPRuntimeOff(cache, gatewayId))
        throw new Error("MCP is unavailable on this gateway.");
      if (!approvalRoutesReady())
        throw new Error("Approval routes are not installed.");
      // An approve binds the fingerprint of the arguments shown; with none
      // there is nothing to bind, so nothing is sent.
      if (decision === "approve" && !/^[a-f0-9]{64}$/i.test(argsHash || ""))
        throw new Error("The arguments to approve are not shown.");
      const knownDecision = cache.getQueryData(key)?.get(approvalId);
      if (knownDecision) return knownDecision;
      const { data } = await axios.post(
        endpoints.gateway.mcpApprovalDecision(approvalId),
        decision === "approve"
          ? { decision, args_hash: argsHash }
          : { decision },
      );
      // A retry sent before the first acknowledgement may finish later. Keep
      // the first acknowledged outcome for this request.
      const decisions = cache.getQueryData(key);
      if (decisions?.has(approvalId)) return decisions.get(approvalId);
      const result = data?.result;
      const status =
        result?.status === "approved" || result?.status === "denied"
          ? result.status
          : decision === "approve"
            ? "approved"
            : "denied";
      const acknowledged = { ...result, status };
      cache.setQueryData(key, new Map(decisions).set(approvalId, acknowledged));
      return acknowledged;
    },
    onSettled: () => {
      // The reply deadline is for the POST, not its follow-up read.
      void cache.invalidateQueries({ queryKey: approvalsKey(gatewayId) });
    },
  });
}
