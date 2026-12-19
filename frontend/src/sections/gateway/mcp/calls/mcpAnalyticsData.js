import { useQuery } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";

export function buildMcpCallLogsHref({
  connectorId,
  userId,
  apiKeyId,
  callId,
  range,
  scope,
} = {}) {
  const params = new URLSearchParams();
  params.set("hub", "calls");
  params.set("sub", "log");
  if (connectorId) params.set("connector_id", String(connectorId));
  if (userId) params.set("user_id", String(userId));
  if (apiKeyId) params.set("api_key_id", String(apiKeyId));
  if (callId) params.set("call", String(callId));
  if (range) params.set("range", String(range));
  if (scope && scope !== "all") params.set("scope", String(scope));
  return `${paths.dashboard.gateway.connectors}?${params.toString()}`;
}

export const MCP_ANALYTICS_RANGES = [
  { id: "24h", label: "24h" },
  { id: "7d", label: "7d" },
  { id: "30d", label: "30d" },
];

export const MCP_ANALYTICS_SCOPES = [
  { id: "all", label: "All" },
  { id: "personal", label: "Personal" },
  { id: "workspace", label: "Workspace" },
];

export function buildEmptyMcpAnalytics(range = "7d", scope = "all") {
  return {
    source: "live",
    range,
    scope,
    summary: {
      total_calls: 0,
      success_rate: 0,
      error_count: 0,
      errors: 0,
      guardrail_blocks: 0,
      p50_latency_ms: 0,
      p95_latency_ms: 0,
      unique_users: 0,
      unique_api_keys: 0,
      active_connectors: 0,
      estimated_spend_usd: 0,
      byo_calls: 0,
      managed_oauth_calls: 0,
    },
    buckets: [],
    apps: [],
    top_apps: [],
    by_user: [],
    by_api_key: [],
    recent_calls: [],
    top_clients: [],
  };
}

export function normalizeMcpAnalytics(raw, { range = "7d", scope = "all" } = {}) {
  const payload = raw?.result && typeof raw.result === "object" ? raw.result : raw;
  if (!payload || typeof payload !== "object") {
    return buildEmptyMcpAnalytics(range, scope);
  }
  const summary =
    payload.summary && typeof payload.summary === "object" ? payload.summary : {};
  const apps = Array.isArray(payload.apps)
    ? payload.apps
    : Array.isArray(payload.top_apps)
      ? payload.top_apps
      : [];
  const errors = Number(summary.errors ?? summary.error_count ?? 0);

  return {
    source: payload.source || "live",
    range: payload.range || range,
    scope: payload.scope || scope,
    summary: {
      total_calls: Number(summary.total_calls ?? 0),
      success_rate: Number(summary.success_rate ?? 0),
      error_count: errors,
      errors,
      guardrail_blocks: Number(summary.guardrail_blocks ?? 0),
      p50_latency_ms: Number(summary.p50_latency_ms ?? 0),
      p95_latency_ms: Number(summary.p95_latency_ms ?? 0),
      unique_users: Number(summary.unique_users ?? 0),
      unique_api_keys: Number(summary.unique_api_keys ?? 0),
      active_connectors: Number(summary.active_connectors ?? apps.length),
      estimated_spend_usd: Number(summary.estimated_spend_usd ?? 0),
      byo_calls: Number(summary.byo_calls ?? 0),
      managed_oauth_calls: Number(summary.managed_oauth_calls ?? 0),
    },
    buckets: Array.isArray(payload.buckets) ? payload.buckets : [],
    apps,
    top_apps: apps,
    by_user: Array.isArray(payload.by_user) ? payload.by_user : [],
    by_api_key: Array.isArray(payload.by_api_key) ? payload.by_api_key : [],
    recent_calls: Array.isArray(payload.recent_calls) ? payload.recent_calls : [],
    top_clients: Array.isArray(payload.top_clients) ? payload.top_clients : [],
  };
}

export function formatCompactNumber(value) {
  const n = Number(value) || 0;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString();
}

export function formatCurrencyUsd(value) {
  const n = Number(value) || 0;
  return `$${n.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function buildMcpAnalyticsParams({
  range = "7d",
  scope = "all",
  connectorId = "",
  apiKeyId = "",
  userId = "",
} = {}) {
  const params = { range, scope };
  if (connectorId) params.connector_id = connectorId;
  if (apiKeyId) params.api_key_id = apiKeyId;
  if (userId) params.user_id = userId;
  return params;
}

export function resolveMcpAnalyticsUrl(gatewayId) {
  if (gatewayId) {
    return (
      endpoints?.gateway?.mcpAnalytics?.(gatewayId) ||
      apiPath("/agentcc/gateways/{gateway_id}/mcp-analytics/", {
        gateway_id: gatewayId,
      })
    );
  }
  return (
    endpoints?.gateway?.mcpAnalyticsOrg || apiPath("/agentcc/mcp/analytics/")
  );
}

export function useMcpAnalytics(
  gatewayId,
  { range = "7d", scope = "all", connectorId = "", apiKeyId = "", userId = "" } = {},
) {
  const params = buildMcpAnalyticsParams({
    range,
    scope,
    connectorId,
    apiKeyId,
    userId,
  });
  const url = resolveMcpAnalyticsUrl(gatewayId);

  return useQuery({
    queryKey: ["gateway-mcp-analytics", gatewayId || "org", params],
    queryFn: async () => {
      const res = await axios.get(url, { params });
      return normalizeMcpAnalytics(res?.data ?? res, { range, scope });
    },
    staleTime: 20_000,
    retry: false,
    meta: { errorHandled: true },
  });
}
