import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { formatCompactNumber, formatCurrencyUsd } from "./mcpAnalyticsData";

function KpiTile({ label, value, detail, testId }) {
  return (
    <Box
      data-testid={testId}
      sx={{
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 0.65,
        minWidth: 0,
      }}
    >
      <Typography typography="s3" color="text.secondary" fontWeight={500}>
        {label}
      </Typography>
      <Typography
        variant="h5"
        color="text.primary"
        fontWeight={700}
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
  const errorCount = summary?.error_count ?? 0;
  const guardrailBlocks = summary?.guardrail_blocks ?? 0;
  const p50 = summary?.p50_latency_ms ?? 0;
  const p95 = summary?.p95_latency_ms ?? 0;
  const estimatedSpend = summary?.estimated_spend_usd ?? 0;
  const byoCalls = summary?.byo_calls ?? 0;
  const managedCalls = summary?.managed_oauth_calls ?? 0;

  return (
    <Box
      data-testid="mcp-analytics-kpi-strip"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "1fr",
          sm: "repeat(2, minmax(0, 1fr))",
          lg: "repeat(4, minmax(0, 1fr))",
        },
        gap: 1.5,
        minWidth: 0,
      }}
    >
      <KpiTile
        testId="mcp-kpi-total-calls"
        label="Total Tool Calls"
        value={formatCompactNumber(totalCalls)}
        detail={`${formatCompactNumber(byoCalls)} BYO · ${formatCompactNumber(managedCalls)} Managed OAuth`}
      />
      <KpiTile
        testId="mcp-kpi-success-rate"
        label="Success Rate"
        value={`${Number(successRate).toFixed(1)}%`}
        detail={`${errorCount.toLocaleString()} errors · ${guardrailBlocks.toLocaleString()} guardrail blocks`}
      />
      <KpiTile
        testId="mcp-kpi-latency"
        label="p50 / p95 Latency"
        value={`${p50} ms / ${p95} ms`}
        detail="Zero-LLM dynamic router · < 4 ms overhead"
      />
      <KpiTile
        testId="mcp-kpi-spend"
        label="Estimated MCP Spend"
        value={formatCurrencyUsd(estimatedSpend)}
        detail="$0.24/1K BYO · $1.50/1K Managed OAuth · 100K free"
      />
    </Box>
  );
}

McpAnalyticsKpiStrip.propTypes = {
  summary: PropTypes.shape({
    total_calls: PropTypes.number,
    success_rate: PropTypes.number,
    error_count: PropTypes.number,
    guardrail_blocks: PropTypes.number,
    p50_latency_ms: PropTypes.number,
    p95_latency_ms: PropTypes.number,
    estimated_spend_usd: PropTypes.number,
    byo_calls: PropTypes.number,
    managed_oauth_calls: PropTypes.number,
  }),
};
