import React from "react";
import { Skeleton } from "@mui/material";
import { getVoiceCallFilterField } from "src/sections/projects/LLMTracing/voiceCallFilterFields";
import { AGENT_TYPES } from "../constants";
import { generateAnnotationColumnsFromConfig } from "./annotationColumns";
import CallLogsCellRenderer from "./CallLogsCellRenderer";
import TalkRatioCell from "./TalkRatioCell";
import VoiceCostCell from "./VoiceCostCell";
import { generateEvalColumnsFromConfig } from "./voiceEvalColumns";
import VoiceLatencyCell from "./VoiceLatencyCell";
import VoiceTokenCell from "./VoiceTokenCell";
import withVoiceQuickFilter from "./withVoiceQuickFilter";

const voiceColumnLabel = (responseKey) => {
  const field = getVoiceCallFilterField(responseKey);
  return field?.columnLabel || field?.label || responseKey;
};

const LoadingSkeleton = () => {
  return (
    <Skeleton
      variant="rectangular"
      width="80%"
      sx={{
        mx: 1,
        borderRadius: "4px",
      }}
      height={15}
    />
  );
};

// Quick-filterable voice columns, keyed by grid field; `id` is the backend
// filter id. Anything absent either has no backend filter or its displayed
// value doesn't match what the filter compares against.
const VOICE_QUICK_FILTER_COLUMNS = {
  duration_seconds: {
    id: "duration",
    name: "Duration",
    groupBy: "System Metrics",
  },
  avg_agent_latency_ms: {
    id: "avg_agent_latency_ms",
    name: "Agent latency",
    groupBy: "System Metrics",
  },
  turn_count: {
    id: "turn_count",
    name: "Turn count",
    groupBy: "System Metrics",
  },
  agent_talk_percentage: {
    id: "agent_talk_percentage",
    name: "% agent talk",
    groupBy: "System Metrics",
  },
  user_interruption_count: {
    id: "user_interruption_count",
    name: "User interruptions",
    groupBy: "System Metrics",
  },
  ai_interruption_count: {
    id: "ai_interruption_count",
    name: "Agent interruption",
    groupBy: "System Metrics",
  },
  user_wpm: { id: "user_wpm", name: "User WPM", groupBy: "System Metrics" },
  bot_wpm: { id: "bot_wpm", name: "Agent WPM", groupBy: "System Metrics" },
  // No `groupBy` on purpose: this one is text, and the `System Metrics` branch
  // in applyQuickFilters assumes numeric — it would emit
  // `filter_value: ["customer-ended-call", ""]` into the number popover.
  ended_reason: { id: "ended_reason", name: "Ended reason" },
};

// VoiceLatencyCell displays `avg_agent_latency_ms || turnLatencyAverage`, but
// this column only filters the former — `turnLatencyAverage` is a separate
// backend column (aliased `response_time`). Suppress the affordance when the
// number on screen came from the fallback, so a click can never filter a value
// the row never displayed. Returning null hides the button.
export const getAgentLatencyFilterValue = (params) => {
  const value = Number(params?.data?.avg_agent_latency_ms);
  return Number.isFinite(value) && value > 0 ? value : null;
};

const VOICE_QUICK_FILTER_VALUE_GETTERS = {
  avg_agent_latency_ms: getAgentLatencyFilterValue,
};

const withQuickFilterIfSupported = (column) => {
  const sourceColumn = VOICE_QUICK_FILTER_COLUMNS[column.field];
  if (!sourceColumn || !column.cellRenderer) return column;
  return {
    ...column,
    context: { ...column.context, sourceColumn },
    cellRenderer: withVoiceQuickFilter(
      column.cellRenderer,
      VOICE_QUICK_FILTER_VALUE_GETTERS[column.field],
    ),
  };
};

// Generate AG Grid columns from evalOutputs
export const getCallLogsColumnDefs = (
  _rows = [],
  isLoading = false,
  agentType,
  module = null,
  config = null,
  expandedMetrics = [],
) => {
  const evalItems = [];
  const annotationItems = [];
  (config || []).forEach((item) => {
    if (item.annotation_label_type === null) evalItems.push(item);
    else annotationItems.push(item);
  });

  const evalColumns = generateEvalColumnsFromConfig(evalItems);
  const annotationColumns =
    module !== "simulate"
      ? generateAnnotationColumnsFromConfig(annotationItems, expandedMetrics)
      : [];
  const baseColumns = [
    // ── Identity ──────────────────────────────────────────────────────
    {
      headerName:
        agentType === AGENT_TYPES.CHAT ? "Chat Details" : "Call Details",
      field: "call_summary",
      flex: 2,
      minWidth: 200,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("status"),
      field: "status",
      flex: 0,
      minWidth: 100,
      width: 140,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("duration_seconds"),
      field: "duration_seconds",
      flex: 0,
      minWidth: 90,
      cellRenderer: CallLogsCellRenderer,
    },

    // ── Performance ───────────────────────────────────────────────────
    {
      headerName: voiceColumnLabel("avg_agent_latency_ms"),
      field: "avg_agent_latency_ms",
      flex: 0,
      minWidth: 140,
      cellRenderer: VoiceLatencyCell,
    },
    {
      headerName: voiceColumnLabel("turn_count"),
      field: "turn_count",
      flex: 0,
      minWidth: 110,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("talk_ratio"),
      field: "talk_ratio",
      flex: 0,
      minWidth: 120,
      cellRenderer: TalkRatioCell,
      hide: true,
    },

    // ── Resources ─────────────────────────────────────────────────────
    {
      headerName: voiceColumnLabel("gen_ai.usage.total_tokens"),
      field: "gen_ai.usage.total_tokens",
      flex: 0,
      // Fit input, output, total, and icons without clipping leading digits.
      minWidth: 300,
      cellRenderer: VoiceTokenCell,
    },
    {
      headerName: voiceColumnLabel("cost_cents"),
      field: "cost_cents",
      flex: 0,
      minWidth: 120,
      cellRenderer: VoiceCostCell,
    },

    // ── Conversation quality ──────────────────────────────────────────
    {
      headerName: voiceColumnLabel("user_interruption_count"),
      field: "user_interruption_count",
      flex: 0,
      minWidth: 140,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("ai_interruption_count"),
      field: "ai_interruption_count",
      flex: 0,
      minWidth: 140,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("ended_reason"),
      field: "ended_reason",
      flex: 1,
      minWidth: 120,
      cellRenderer: CallLogsCellRenderer,
    },

    // ── Secondary (visible, further right) ────────────────────────────
    {
      headerName: "Participant",
      field: "customer_name",
      flex: 1,
      minWidth: 120,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("call_type"),
      field: "call_type",
      flex: 0,
      minWidth: 90,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("user_wpm"),
      field: "user_wpm",
      flex: 0,
      minWidth: 110,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("bot_wpm"),
      field: "bot_wpm",
      flex: 0,
      minWidth: 110,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("agent_talk_percentage"),
      field: "agent_talk_percentage",
      flex: 0,
      minWidth: 130,
      valueGetter: (params) => {
        const direct = params.data?.agent_talk_percentage;
        if (direct != null) return direct;
        const ratio = params.data?.talk_ratio;
        if (ratio && typeof ratio === "object") return ratio.bot_pct;
        return null;
      },
      cellRenderer: CallLogsCellRenderer,
    },

    // ── Technical (hidden by default, togglable via display panel) ────
    {
      headerName: "Customer Phone",
      field: "phone_number",
      flex: 1,
      minWidth: 120,
      hide: true,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("call_id"),
      field: "call_id",
      flex: 1,
      minWidth: 120,
      hide: true,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: "Response Time",
      field: "response_time_ms",
      flex: 0,
      minWidth: 110,
      hide: true,
      cellRenderer: CallLogsCellRenderer,
    },
  ];

  if (isLoading) {
    return baseColumns.map((column) => ({
      ...column,
      cellRenderer: LoadingSkeleton,
      valueGetter: undefined,
    }));
  }

  return [
    ...baseColumns.map(withQuickFilterIfSupported),
    ...evalColumns,
    ...annotationColumns,
  ];
};
