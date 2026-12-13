/**
 * Per-user and per-API-key attribution analytics helpers and log-drilldown
 * URL builders for Gateway Analytics and Connected Accounts.
 */

export function normalizeAttributionRows(rows = [], idField = "user_id") {
  if (!Array.isArray(rows)) return [];
  return rows.map((row) => {
    const requestCount = Number(row?.request_count || 0);
    const errorCount = Number(row?.error_count || 0);
    return {
      id: String(row?.[idField] || ""),
      label:
        row?.display_name ||
        row?.key_name ||
        row?.email ||
        String(row?.[idField] || "Unknown"),
      subtitle: row?.email || row?.key_prefix || "",
      requestCount,
      errorCount,
      errorRate: requestCount > 0 ? errorCount / requestCount : 0,
      totalCost: Number(row?.total_cost || 0),
      totalTokens: Number(row?.total_tokens || 0),
      avgLatencyMs: Number(row?.avg_latency_ms || 0),
      lastSeen: row?.last_seen || null,
    };
  });
}

export function buildAttributionSummary(payload = {}) {
  const summary = payload?.summary || {};
  const totalRequests = Number(summary.total_requests || 0);
  const errorCount = Number(summary.error_count || 0);
  return {
    range: payload?.range || "7d",
    scope: payload?.scope || "all",
    totalRequests,
    errorCount,
    errorRate: totalRequests > 0 ? errorCount / totalRequests : 0,
    totalCost: Number(summary.total_cost || 0),
    totalTokens: Number(summary.total_tokens || 0),
    avgLatencyMs: Number(summary.avg_latency_ms || 0),
    uniqueUsers: Number(summary.unique_users || 0),
    uniqueApiKeys: Number(summary.unique_api_keys || 0),
  };
}

/**
 * Build a gateway request-logs drilldown URL with URL-synced snake_case params.
 */
export function buildLogsDrilldownUrl({
  basePath = "/gateway/logs",
  userId,
  apiKeyId,
  accountPoolId,
  gatewayId,
  isError,
} = {}) {
  const params = new URLSearchParams();
  if (userId) params.set("user_id", String(userId));
  if (apiKeyId) params.set("api_key_id", String(apiKeyId));
  if (accountPoolId) params.set("account_pool_id", String(accountPoolId));
  if (gatewayId) params.set("gateway_id", String(gatewayId));
  if (isError === true) params.set("is_error", "true");
  const qs = params.toString();
  return qs ? `${basePath}?${qs}` : basePath;
}
