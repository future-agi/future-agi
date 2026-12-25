// Per-tool call stats for the Tools list (v1.58.0's Tools tab columns), from
// each tool's `stats` on the mcp-tools read: this organization's stored
// tool calls of the last `window_days` days (agentcc/services/mcp_tool_stats.py).
// `call_count` includes the calls the gateway refused, `denied_count` is those
// refusals, `error_count` the calls that were sent and failed, and
// `error_rate` is error_count over all calls. A tool with no `stats` (a list
// saved before the read sent them) shows dashes, and so does Denied on a read
// from before it sent `denied_count`. A Member's or Viewer's read counts their
// own calls only, as the tool-call log lists them.

import { eventTimeTitle, formatEventTime } from "../../utils/eventTime";
import { OWN_CALLS_ONLY } from "../calls/toolCalls";
import LastCalledCell from "./LastCalledCell";

const DASH = "—";

export const STATS_WINDOW_NOTE =
  "Last 30 days, from this organization's stored tool calls. " +
  "Calls include denied calls; Denied counts calls the gateway refused; " +
  "Errors counts calls that were sent and failed. " +
  OWN_CALLS_ONLY;

// Keys some gateways send under another name.
const ALIASES = { last_called: "last_called_at" };

function stat(data, key) {
  const stats = data?.stats;
  let value = stats?.[key];
  if (value === undefined && ALIASES[key]) value = stats?.[ALIASES[key]];
  // A read with an error rate but no error count: the count is the rate's
  // share of the calls, so Errors never reads as a dash beside a rate.
  if (value === undefined && key === "error_count") {
    const calls = Number(stats?.call_count);
    const rate = Number(stats?.error_rate);
    if (
      stats?.error_rate != null &&
      Number.isFinite(calls) &&
      Number.isFinite(rate)
    ) {
      value = Math.round(calls * rate);
    }
  }
  return value === undefined ? null : value;
}

function hasCalls(data) {
  return Number(stat(data, "call_count")) > 0;
}

export function formatCount(value) {
  return Number.isFinite(value) ? value.toLocaleString("en-US") : DASH;
}

export function formatLatency(value) {
  return Number.isFinite(value) ? `${value.toFixed(1)} ms` : DASH;
}

// `error_rate` is a fraction (0 to 1); a tool with no calls has no rate.
export function formatErrorRate(value, data) {
  return Number.isFinite(value) && hasCalls(data)
    ? `${(value * 100).toFixed(1)}%`
    : DASH;
}

const statColumn = (headerName, colId, key, valueFormatter, minWidth) => ({
  headerName,
  colId,
  valueGetter: ({ data }) => stat(data, key),
  valueFormatter,
  headerTooltip: STATS_WINDOW_NOTE,
  minWidth,
  flex: 0.6,
});

// AG Grid columns for ToolsGrid's `statsColumns` slot. The minimum widths fit
// each header and its values, and keep the whole Tools list within a 1440
// pane (ToolsGrid.g24dLayout.test.jsx).
export const TOOL_STATS_COLUMNS = [
  statColumn(
    "Calls (30 days)",
    "calls",
    "call_count",
    ({ value }) => formatCount(value),
    106,
  ),
  statColumn(
    "Errors",
    "errors",
    "error_count",
    ({ value }) => formatCount(value),
    66,
  ),
  statColumn(
    "Denied",
    "denied",
    "denied_count",
    ({ value }) => formatCount(value),
    70,
  ),
  statColumn(
    "Avg latency",
    "avg_latency",
    "avg_latency_ms",
    ({ value }) => formatLatency(value),
    90,
  ),
  statColumn(
    "Error rate",
    "error_rate",
    "error_rate",
    ({ value, data }) => formatErrorRate(value, data),
    82,
  ),
  {
    ...statColumn(
      "Last called",
      "last_called",
      "last_called",
      ({ value }) => formatEventTime(value),
      136,
    ),
    // The stored instant sorts; the cell reads as the ruled event time.
    cellRenderer: LastCalledCell,
    // The full timestamp on hover.
    tooltipValueGetter: ({ data }) =>
      eventTimeTitle(stat(data, "last_called")) || undefined,
  },
];
