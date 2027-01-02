import { useQuery } from "@tanstack/react-query";
import { paths } from "src/routes/paths";
import { apiPath } from "src/api/contracts/api-surface";
import axios, { endpoints } from "src/utils/axios";

export function buildGatewayLogsHref({ accountPoolId, userId, apiKeyId, logId } = {}) {
  const params = new URLSearchParams();
  if (accountPoolId) params.set("account_pool_id", String(accountPoolId));
  if (userId) params.set("user_id", String(userId));
  if (apiKeyId) params.set("api_key_id", String(apiKeyId));
  if (logId) params.set("log", String(logId));
  const query = params.toString();
  return query ? `${paths.dashboard.gateway.logs}?${query}` : paths.dashboard.gateway.logs;
}

export const ACCOUNT_POOL_ANALYTICS_RANGES = [
  { id: "24h", label: "24h" },
  { id: "7d", label: "7d" },
  { id: "30d", label: "30d" },
  { id: "90d", label: "90d" },
];

export const ACCOUNT_POOL_ANALYTICS_SCOPES = [
  { id: "all", label: "All" },
  { id: "personal", label: "Personal" },
  { id: "workspace", label: "Workspace" },
];

// Only names the server sends (AccountPoolsAnalyticsResponseSerializer in
// agentcc/serializers/account_pools.py). error_rate_pct is already 0 to 100.
export const EMPTY_ACCOUNT_POOL_ANALYTICS = Object.freeze({
  range: "7d",
  scope: "all",
  summary: {
    total_requests: 0,
    total_tokens: 0,
    cached_tokens: 0,
    total_cost_usd: 0,
    error_count: 0,
    error_rate_pct: 0,
    avg_latency_ms: 0,
    unique_users: 0,
    unique_api_keys: 0,
    active_accounts: 0,
  },
  by_account: [],
  by_user: [],
  by_api_key: [],
  recent_logs: [],
});

export function normalizeAccountPoolAnalytics(raw, { range = "7d", scope = "all" } = {}) {
  const payload = raw?.result && typeof raw.result === "object" ? raw.result : raw;
  if (!payload || typeof payload !== "object") {
    return { ...EMPTY_ACCOUNT_POOL_ANALYTICS, range, scope };
  }
  const summary = payload.summary && typeof payload.summary === "object" ? payload.summary : {};
  return {
    range: payload.range || range,
    scope: payload.scope || scope,
    summary: {
      total_requests: Number(summary.total_requests ?? 0),
      total_tokens: Number(summary.total_tokens ?? 0),
      cached_tokens: Number(summary.cached_tokens ?? 0),
      total_cost_usd: Number(summary.total_cost_usd ?? 0),
      error_count: Number(summary.error_count ?? 0),
      error_rate_pct: Number(summary.error_rate_pct ?? 0),
      avg_latency_ms: Number(summary.avg_latency_ms ?? 0),
      unique_users: Number(summary.unique_users ?? 0),
      unique_api_keys: Number(summary.unique_api_keys ?? 0),
      active_accounts: Number(summary.active_accounts ?? 0),
    },
    by_account: Array.isArray(payload.by_account) ? payload.by_account : [],
    by_user: Array.isArray(payload.by_user) ? payload.by_user : [],
    by_api_key: Array.isArray(payload.by_api_key) ? payload.by_api_key : [],
    recent_logs: Array.isArray(payload.recent_logs) ? payload.recent_logs : [],
  };
}

export function buildAccountPoolAnalyticsParams({
  range = "7d",
  scope = "all",
  accountPoolId = "",
  apiKeyId = "",
  userId = "",
} = {}) {
  const params = { range, scope };
  if (accountPoolId) params.account_pool_id = accountPoolId;
  if (apiKeyId) params.api_key_id = apiKeyId;
  if (userId) params.user_id = userId;
  return params;
}

export function useAccountPoolAnalytics({
  range = "7d",
  scope = "all",
  accountPoolId = "",
  apiKeyId = "",
  userId = "",
  enabled = true,
} = {}) {
  const params = buildAccountPoolAnalyticsParams({
    range,
    scope,
    accountPoolId,
    apiKeyId,
    userId,
  });
  const url =
    endpoints?.gateway?.accountPoolsAnalytics || apiPath("/agentcc/account-pools/analytics/");

  return useQuery({
    queryKey: ["gateway", "account-pools", "analytics", params],
    queryFn: async () => {
      const res = await axios.get(url, {
        params,
        timeout: 20000,
        meta: { errorHandled: true },
      });
      return normalizeAccountPoolAnalytics(res?.data ?? res, { range, scope });
    },
    enabled,
    staleTime: 15000,
    retry: false,
    meta: { errorHandled: true },
  });
}
