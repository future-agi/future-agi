import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { formatCompactNumber } from "./mcpAnalyticsData";

function KpiTile({ label, value, detail, testId }) {
  return (
    <Box
      data-testid={testId}
      sx={{
        p: 2,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 0.5,
        minWidth: 0,
      }}
    >
      <Typography typography="s3" color="text.secondary" fontWeight={500}>
        {label}
      </Typography>
      <Typography
        variant="h5"
        color="text.primary"
        fontWeight={600}
        sx={{ fontVariantNumeric: "tabular-nums", lineHeight: 1.2 }}
      >
        {value}
      </Typography>
      <Typography
        typography="s3"
        color="text.secondary"
        sx={{ fontVariantNumeric: "tabular-nums", lineHeight: 1.4 }}
      >
        {detail}
      </Typography>
    </Box>
  );
}

KpiTile.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  detail: PropTypes.string.isRequired,
  testId: PropTypes.string,
};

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
    <Box
      data-testid="mcp-analytics-kpi-strip"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "1fr",
          sm: "repeat(2, minmax(0, 1fr))",
          md: "repeat(3, minmax(0, 1fr))",
          lg: "repeat(6, minmax(0, 1fr))",
        },
        gap: 1.5,
        minWidth: 0,
      }}
    >
      <KpiTile
        testId="mcp-kpi-total-calls"
        label="Total Calls"
        value={formatCompactNumber(totalCalls)}
        detail={`${activeConnectors.toLocaleString()} active ${activeConnectors === 1 ? "connector" : "connectors"}`}
      />
      <KpiTile
        testId="mcp-kpi-success-rate"
        label="Success Rate"
        value={`${Number(successRate).toFixed(1)}%`}
        detail={`${errorCount.toLocaleString()} errors`}
      />
      <KpiTile
        testId="mcp-kpi-latency"
        label="p50 Latency"
        value={`${Math.round(Number(p50))} ms`}
        detail="Median tool execution latency"
      />
      <KpiTile
        testId="mcp-kpi-p95-latency"
        label="p95 Latency"
        value={`${Math.round(Number(p95))} ms`}
        detail="95th percentile tool latency"
      />
      <KpiTile
        testId="mcp-kpi-guardrails"
        label="Guardrail Blocks"
        value={guardrailBlocks.toLocaleString()}
        detail="Blocked by policy or approval gate"
      />
      <KpiTile
        testId="mcp-kpi-actors"
        label="Unique Users & API Keys"
        value={`${uniqueUsers.toLocaleString()} users · ${uniqueKeys.toLocaleString()} keys`}
        detail="Attributed callers in window"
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
