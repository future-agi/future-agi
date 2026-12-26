import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import MetricStrip from "src/components/metric-strip";

import { formatCompactNumber } from "./mcpAnalyticsData";

export default function McpAnalyticsKpiStrip({ summary }) {
  const totalCalls = summary?.total_calls ?? 0;
  const successRate = summary?.success_rate ?? 0;
  const errorCount = summary?.errors ?? summary?.error_count ?? 0;
  const guardrailBlocks = summary?.guardrail_blocks ?? 0;
  const p50 = summary?.p50_latency_ms ?? 0;
  const p95 = summary?.p95_latency_ms ?? 0;
  const uniqueUsers = summary?.unique_users ?? 0;
  const uniqueKeys = summary?.unique_api_keys ?? 0;
  const activeConnectors = summary?.active_connectors ?? 0;

  return (
    <Box data-testid="mcp-analytics-kpi-strip" sx={{ minWidth: 0 }}>
      <MetricStrip
        sx={{
          gridTemplateColumns: {
            xs: "1fr",
            sm: "repeat(2, minmax(0, 1fr))",
            md: "repeat(3, minmax(0, 1fr))",
            lg: "repeat(6, minmax(0, 1fr))",
          },
        }}
        items={[
          {
            key: "total-calls",
            testId: "mcp-kpi-total-calls",
            label: "Total Calls",
            value: formatCompactNumber(totalCalls),
            hint: `${activeConnectors.toLocaleString()} active ${activeConnectors === 1 ? "connector" : "connectors"}`,
          },
          {
            key: "success-rate",
            testId: "mcp-kpi-success-rate",
            label: "Success Rate",
            value: `${Number(successRate).toFixed(1)}%`,
            hint: `${errorCount.toLocaleString()} errors`,
          },
          {
            key: "latency",
            testId: "mcp-kpi-latency",
            label: "p50 Latency",
            value: `${Math.round(Number(p50))} ms`,
            hint: "Median tool execution latency",
          },
          {
            key: "p95-latency",
            testId: "mcp-kpi-p95-latency",
            label: "p95 Latency",
            value: `${Math.round(Number(p95))} ms`,
            hint: "95th percentile tool latency",
          },
          {
            key: "guardrails",
            testId: "mcp-kpi-guardrails",
            label: "Guardrail Blocks",
            value: guardrailBlocks.toLocaleString(),
            hint: "Blocked by policy or approval gate",
          },
          {
            key: "actors",
            testId: "mcp-kpi-actors",
            label: "Unique Users & API Keys",
            value: `${uniqueUsers.toLocaleString()} users · ${uniqueKeys.toLocaleString()} keys`,
            hint: "Attributed callers in window",
          },
        ]}
      />
    </Box>
  );
}

McpAnalyticsKpiStrip.propTypes = {
  summary: PropTypes.shape({
    total_calls: PropTypes.number,
    success_rate: PropTypes.number,
    error_count: PropTypes.number,
    errors: PropTypes.number,
    guardrail_blocks: PropTypes.number,
    p50_latency_ms: PropTypes.number,
    p95_latency_ms: PropTypes.number,
    unique_users: PropTypes.number,
    unique_api_keys: PropTypes.number,
    active_connectors: PropTypes.number,
  }),
};
