import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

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

const RANGE_MULTIPLIER = {
  "24h": 0.16,
  "7d": 1,
  "30d": 4.2,
};

const BASE_APPS = [
  {
    id: "slack",
    name: "Slack",
    scope: "personal",
    calls: 4210,
    success_rate: 99.6,
    p50_latency_ms: 82,
    guardrail_blocks: 4,
    errors: 13,
    top_tool: "slack_post_message",
  },
  {
    id: "github",
    name: "GitHub",
    scope: "personal",
    calls: 3680,
    success_rate: 99.4,
    p50_latency_ms: 118,
    guardrail_blocks: 7,
    errors: 15,
    top_tool: "github_create_pull_request",
  },
  {
    id: "hubspot",
    name: "HubSpot",
    scope: "workspace",
    calls: 2940,
    success_rate: 99.1,
    p50_latency_ms: 146,
    guardrail_blocks: 11,
    errors: 16,
    top_tool: "hubspot_search_contacts",
  },
  {
    id: "notion",
    name: "Notion",
    scope: "personal",
    calls: 2410,
    success_rate: 99.7,
    p50_latency_ms: 96,
    guardrail_blocks: 2,
    errors: 5,
    top_tool: "notion_query_database",
  },
  {
    id: "figma",
    name: "Figma",
    scope: "personal",
    calls: 1520,
    success_rate: 99.5,
    p50_latency_ms: 134,
    guardrail_blocks: 1,
    errors: 7,
    top_tool: "figma_get_file_nodes",
  },
  {
    id: "gmail",
    name: "Gmail",
    scope: "personal",
    calls: 1380,
    success_rate: 99.2,
    p50_latency_ms: 112,
    guardrail_blocks: 5,
    errors: 6,
    top_tool: "gmail_search_messages",
  },
  {
    id: "higgsfield",
    name: "Higgsfield AI",
    scope: "personal",
    calls: 890,
    success_rate: 98.9,
    p50_latency_ms: 215,
    guardrail_blocks: 3,
    errors: 7,
    top_tool: "higgsfield_generate_video",
  },
  {
    id: "jira",
    name: "Jira",
    scope: "workspace",
    calls: 1790,
    success_rate: 99.3,
    p50_latency_ms: 128,
    guardrail_blocks: 6,
    errors: 7,
    top_tool: "jira_create_issue",
  },
];

const BASE_CLIENTS = [
  { id: "omega-console", name: "Omega Console", share: 0.41 },
  { id: "claude-code", name: "Claude Code", share: 0.29 },
  { id: "cursor", name: "Cursor", share: 0.19 },
  { id: "sdk", name: "Python / TS SDK", share: 0.11 },
];

const BUCKET_LABELS = {
  "24h": ["00:00", "04:00", "08:00", "12:00", "16:00", "20:00"],
  "7d": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
  "30d": ["Wk 1", "Wk 2", "Wk 3", "Wk 4"],
};

export function buildFallbackMcpAnalytics(range = "7d", scope = "all") {
  const mult = RANGE_MULTIPLIER[range] ?? 1;
  const filteredApps = BASE_APPS.filter(
    (app) => scope === "all" || app.scope === scope,
  ).map((app) => ({
    ...app,
    calls: Math.max(1, Math.round(app.calls * mult)),
    guardrail_blocks: Math.max(0, Math.round(app.guardrail_blocks * mult)),
    errors: Math.max(0, Math.round(app.errors * mult)),
  }));

  const totalCalls = filteredApps.reduce((acc, a) => acc + a.calls, 0);
  const errorCount = filteredApps.reduce((acc, a) => acc + a.errors, 0);
  const guardrailBlocks = filteredApps.reduce(
    (acc, a) => acc + a.guardrail_blocks,
    0,
  );
  const successRate =
    totalCalls > 0
      ? Number(
          (((totalCalls - errorCount - guardrailBlocks) / totalCalls) * 100).toFixed(1),
        )
      : 100;
  const byoCalls = Math.round(totalCalls * 0.68);
  const managedCalls = Math.max(0, totalCalls - byoCalls);
  const billableRatio = Math.max(0, totalCalls - 100_000) / Math.max(1, totalCalls);
  const estimatedSpend = Number(
    (
      ((byoCalls * billableRatio) / 1000) * 0.24 +
      ((managedCalls * billableRatio) / 1000) * 1.5
    ).toFixed(2),
  );

  const labels = BUCKET_LABELS[range] || BUCKET_LABELS["7d"];
  const weights = labels.map((_, idx) => 0.8 + ((idx * 17) % 5) * 0.11);
  const weightSum = weights.reduce((a, b) => a + b, 0);
  const buckets = labels.map((label, idx) => {
    const share = weights[idx] / weightSum;
    const bucketErrors = Math.round(errorCount * share);
    const bucketBlocks = Math.round(guardrailBlocks * share);
    const bucketSuccess = Math.max(
      0,
      Math.round(totalCalls * share) - bucketErrors - bucketBlocks,
    );
    return {
      label,
      success_calls: bucketSuccess,
      errors: bucketErrors,
      guardrail_blocks: bucketBlocks,
    };
  });

  const topClients = BASE_CLIENTS.map((c) => ({
    id: c.id,
    name: c.name,
    calls: Math.round(totalCalls * c.share),
    share_pct: Math.round(c.share * 100),
  }));

  return {
    range,
    scope,
    summary: {
      total_calls: totalCalls,
      success_rate: successRate,
      error_count: errorCount,
      guardrail_blocks: guardrailBlocks,
      p50_latency_ms: scope === "workspace" ? 138 : 114,
      p95_latency_ms: scope === "workspace" ? 312 : 268,
      estimated_spend_usd: estimatedSpend,
      byo_calls: byoCalls,
      managed_oauth_calls: managedCalls,
    },
    buckets,
    top_apps: filteredApps,
    top_clients: topClients,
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

export function useMcpAnalytics(gatewayId, { range = "7d", scope = "all" } = {}) {
  return useQuery({
    queryKey: ["gateway-mcp-analytics", gatewayId, range, scope],
    queryFn: async () => {
      try {
        const url = endpoints.gateway.mcpAnalytics(gatewayId || "default");
        const { data } = await axios.get(url, { params: { range, scope } });
        const payload = data?.result || data;
        if (payload && typeof payload === "object" && payload.summary) {
          return { ...payload, source: "live" };
        }
      } catch {
        // The analytics endpoint is optional; fall through to the preview.
      }
      return { ...buildFallbackMcpAnalytics(range, scope), source: "preview" };
    },
    staleTime: 20_000,
    retry: false,
  });
}
