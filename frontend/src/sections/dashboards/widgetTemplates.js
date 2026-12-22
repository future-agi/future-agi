/**
 * Starter widget templates for the dashboard widget editor.
 *
 * Each template uses canonical trace system metric/breakdown identities from
 * tracer/services/clickhouse/query_builders/dashboard.py and prefills the
 * editor form without persisting any template-specific field.
 */

const WIDGET_TEMPLATES = [
  {
    id: "daily-traces",
    name: "Daily Traces",
    description: "Distinct trace volume per day over the last 7 days",
    icon: "solar:chart-2-linear",
    queryConfig: {
      metrics: [
        {
          id: "trace_count",
          name: "trace_count",
          displayName: "Trace Count",
          type: "system_metric",
          source: "traces",
          aggregation: "count_distinct",
          dataType: "number",
        },
      ],
      filters: [],
      breakdowns: [],
      timeRange: { preset: "7D" },
      granularity: "day",
    },
    chartConfig: {
      chartType: "column",
    },
  },
  {
    id: "p95-latency",
    name: "P95 Latency",
    description: "95th percentile trace latency over the last 7 days",
    icon: "solar:clock-circle-linear",
    queryConfig: {
      metrics: [
        {
          id: "latency",
          name: "latency",
          displayName: "Latency",
          type: "system_metric",
          source: "traces",
          aggregation: "p95",
          dataType: "number",
        },
      ],
      filters: [],
      breakdowns: [],
      timeRange: { preset: "7D" },
      granularity: "day",
    },
    chartConfig: {
      chartType: "line",
    },
  },
  {
    id: "cost-by-model",
    name: "Cost by Model",
    description: "Total trace cost broken down by model",
    icon: "solar:pie-chart-2-linear",
    queryConfig: {
      metrics: [
        {
          id: "cost",
          name: "cost",
          displayName: "Cost",
          type: "system_metric",
          source: "traces",
          aggregation: "sum",
          dataType: "number",
        },
      ],
      filters: [],
      breakdowns: [
        {
          id: "model",
          name: "model",
          displayName: "Model",
          type: "system_metric",
          source: "traces",
          dataType: "string",
        },
      ],
      timeRange: { preset: "7D" },
      granularity: "day",
    },
    chartConfig: {
      chartType: "pie",
    },
  },
  {
    id: "error-rate",
    name: "Error Rate",
    description: "Average trace error rate over the last 7 days",
    icon: "solar:danger-circle-linear",
    queryConfig: {
      metrics: [
        {
          id: "error_rate",
          name: "error_rate",
          displayName: "Error Rate",
          type: "system_metric",
          source: "traces",
          aggregation: "avg",
          dataType: "number",
        },
      ],
      filters: [],
      breakdowns: [],
      timeRange: { preset: "7D" },
      granularity: "day",
    },
    chartConfig: {
      chartType: "line",
    },
  },
];

export default WIDGET_TEMPLATES;
