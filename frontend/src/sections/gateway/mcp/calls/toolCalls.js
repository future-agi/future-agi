import {
  formatExactMoney,
  multiplyMoneyValues,
} from "src/sections/common/format/money";
// Pure helpers for the Tool calls view: the API's filters, its cursor, and
// how a recorded call reads.

import { billingModeLabel } from "../../utils/providerLabel";
import { isApprovalId } from "../approvals/approvalId";

export const PAGE_SIZE = 50;

// The API answers a Member or a Viewer with their own calls only, so an empty
// list must not read as "nobody made a call".
export const OWN_CALLS_ONLY =
  "Only an organization Owner or Admin sees other people's calls.";

// Outcomes of an mcp-tool-call-v1 record (agentcc/models/mcp_tool_call.py).
export const OUTCOMES = [
  { value: "success", label: "Success", tone: "healthy" },
  { value: "is_error", label: "Tool error", tone: "warning" },
  { value: "denied", label: "Denied", tone: "error" },
  { value: "error", label: "Error", tone: "error" },
  { value: "timeout", label: "Timed out", tone: "error" },
  { value: "cancelled", label: "Cancelled", tone: "neutral" },
];

export function outcomeOf(value) {
  return (
    OUTCOMES.find((outcome) => outcome.value === value) || {
      value,
      label: value ? String(value) : "Unknown",
      tone: "neutral",
    }
  );
}

// A call the approval gate held: the gateway refused it in band with
// approval_required and opened an approval, so the tool did not run and the
// agent may retry once an admin decides. It reads as its own amber outcome,
// never as a red "Denied". A call refused for another reason (including
// approval_mismatch, a retry whose approval does not fit) stays denied.
export const HELD_FOR_APPROVAL = Object.freeze({
  value: "held_for_approval",
  label: "Held for approval",
  tone: "warning",
});

export const HELD_CALL_LABEL = "Held for approval - not run";

// An admin's Try a tool is refused with the same code when the tool needs an
// approval, but no approval is opened for it (the gateway's checkApproval), so
// it stays "Denied".
export function isHeldForApproval(call) {
  if (!call || call.outcome !== "denied") return false;
  if (call.principal_kind === "admin") return false;
  if (call.error_code) return call.error_code === "approval_required";
  return call.error_class === "approval_required";
}

/** How one recorded call ended, with held calls apart from denied ones. */
export function callOutcomeOf(call) {
  return isHeldForApproval(call) ? HELD_FOR_APPROVAL : outcomeOf(call?.outcome);
}

// Only link to Approvals when the call names a specific request.
export function approvalHrefOf(call, base) {
  if (!isHeldForApproval(call)) return null;
  // Only an approval the server resolved in the caller's organization (it
  // has a status) is linked; a bare stored reference never is.
  const approval = call.outcomes?.approval;
  const approvalId = approval?.status ? approval.approval_id : null;
  return isApprovalId(approvalId)
    ? `${base}?tab=approvals&approval=${encodeURIComponent(approvalId)}`
    : null;
}

// How a caller authenticated (record principal_kind), in words. The raw kind
// is never shown (1122 A17); an unknown one reads as "Other caller".
const CALLER_KINDS = {
  key: "API key",
  oauth: "OAuth sign-in",
  runtime: "Agent runtime",
  callback: "Callback token",
  admin: "Admin",
};

export function callerLabel(kind) {
  if (!kind) return undefined;
  return CALLER_KINDS[kind] || "Other caller";
}

// The Key a call used: its name, "Unnamed key" for a key without one, else
// how the caller signed in. An id is never shown (it is behind Copy key
// reference).
export function keyLabel(keyNames, row) {
  if (row?.api_key_id) return (keyNames || {})[row.api_key_id] || "Unnamed key";
  return callerLabel(row?.principal_kind) || "—";
}

export const RANGES = [
  { value: "1h", label: "Last hour", ms: 60 * 60 * 1000 },
  { value: "24h", label: "Last 24 hours", ms: 24 * 60 * 60 * 1000 },
  { value: "7d", label: "Last 7 days", ms: 7 * 24 * 60 * 60 * 1000 },
  { value: "30d", label: "Last 30 days", ms: 30 * 24 * 60 * 60 * 1000 },
  { value: "all", label: "All time", ms: null },
];

// Latency floors the list can filter on (min_latency_ms, in ms).
export const LATENCIES = [
  { value: "100", label: "Over 100 ms" },
  { value: "1000", label: "Over 1 s" },
  { value: "5000", label: "Over 5 s" },
];

// The connection scope Analytics opens the list with (?scope=), counted by the
// same rule on the server (agentcc/views/mcp_analytics.py filter_scope).
export const SCOPES = [
  { value: "personal", label: "Personal" },
  { value: "workspace", label: "Workspace" },
];

export const EMPTY_FILTERS = Object.freeze({
  runId: "",
  agentId: "",
  apiKeyId: "",
  scope: "",
  userId: "",
  connectorId: "",
  billingMode: "",
  serverId: "",
  tool: "",
  outcome: "",
  minLatency: "",
  range: "all",
});

/** How many of the filters (and the time range) are set. */
export function activeFilterCount(filters) {
  return [
    filters.runId,
    filters.agentId,
    filters.apiKeyId,
    filters.scope,
    filters.userId,
    filters.connectorId,
    filters.billingMode,
    filters.serverId,
    filters.tool,
    filters.outcome,
    filters.minLatency,
    filters.range && filters.range !== "all",
  ].filter(Boolean).length;
}

export function hasFilters(filters) {
  return Boolean(
    filters.runId ||
      filters.agentId ||
      filters.apiKeyId ||
      filters.scope ||
      filters.userId ||
      filters.connectorId ||
      filters.billingMode ||
      filters.serverId ||
      filters.tool ||
      filters.outcome ||
      filters.minLatency ||
      (filters.range && filters.range !== "all"),
  );
}

// The query the list API takes (agentcc/views/mcp_tool_calls.py); it has no
// virtual-server filter, so none is sent.
export function toolCallParams(filters, now = new Date()) {
  const params = { limit: PAGE_SIZE };
  if (filters.runId) params.run_id = filters.runId;
  if (filters.agentId) params.agent_id = filters.agentId;
  if (filters.apiKeyId) params.api_key_id = filters.apiKeyId;
  if (filters.scope && filters.scope !== "all") params.scope = filters.scope;
  if (filters.userId) params.user_id = filters.userId;
  if (filters.connectorId) params.connector_id = filters.connectorId;
  if (filters.billingMode) params.billing_mode = filters.billingMode;
  if (filters.serverId) params.server_id = filters.serverId;
  if (filters.tool) params.tool = filters.tool;
  if (filters.outcome) params.outcome = filters.outcome;
  if (filters.minLatency) params.min_latency_ms = Number(filters.minLatency);
  const range = RANGES.find((r) => r.value === filters.range);
  if (range?.ms) params.from = new Date(now.getTime() - range.ms).toISOString();
  return params;
}

// The export's query: the list's filters, without its page size or cursor.
export function toolCallExportParams(filters, now = new Date()) {
  // eslint-disable-next-line no-unused-vars
  const { limit, ...params } = toolCallParams(filters, now);
  return params;
}

// DRF cursor pagination gives the next page as a full URL.
export function cursorFrom(nextUrl) {
  if (!nextUrl) return undefined;
  try {
    return (
      new URL(nextUrl, "http://localhost").searchParams.get("cursor") ??
      undefined
    );
  } catch {
    return undefined;
  }
}

// A virtual server's id as the gateway reads it -> its title (or slug), from
// the org's mcp config. A server's stored id comes first. A server is also
// known by its name (its slug), unless another server has that name as its
// stored id.
export function virtualServerNames(mcp) {
  const names = {};
  const servers = mcp?.virtual_servers;
  if (!servers || typeof servers !== "object") return names;
  const entries = Object.entries(servers);
  const nameOf = (slug, entry) =>
    (typeof entry?.title === "string" ? entry.title.trim() : "") || slug;
  entries.forEach(([slug, entry]) => {
    if (entry?.id) names[entry.id] = nameOf(slug, entry);
  });
  entries.forEach(([slug, entry]) => {
    if (!Object.hasOwn(names, slug)) names[slug] = nameOf(slug, entry);
  });
  return names;
}

// The tool's own name: the upstream one when the record has it, else the
// exposed name without its "<server>__" prefix.
export function toolLabel(call) {
  if (call?.upstream_tool) return call.upstream_tool;
  const tool = call?.tool || "";
  const prefix = `${call?.server_id}__`;
  return call?.server_id && tool.startsWith(prefix)
    ? tool.slice(prefix.length)
    : tool;
}

// Integer micros (USD x 1e6) as dollars; zero reads as $0.
export function formatMicros(micros) {
  return formatExactMoney(multiplyMoneyValues(micros, "0.000001"), {
    minimumFractionDigits: Number(micros) === 0 ? 0 : 2,
  });
}

export function formatBytes(bytes) {
  if (bytes === null || bytes === undefined) return "—";
  const value = Number(bytes);
  if (Number.isNaN(value)) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

/** A call's billing mode by its one name ("Managed", "Own key"), or "—". */
export function billingLabel(mode) {
  return billingModeLabel(mode) || "—";
}
