import { describe, expect, it } from "vitest";
import {
  buildWidgetAlertCreateUrl,
  canCreateAlertFromWidget,
  extractWidgetAlertFilters,
  extractWidgetAlertProject,
  mapWidgetMetricToAlertPrefill,
} from "../widgetAlertPrefill";

describe("widgetAlertPrefill", () => {
  it("gates SQL widgets out of alert creation", () => {
    expect(canCreateAlertFromWidget(null)).toBe(false);
    expect(
      canCreateAlertFromWidget({ id: "w-sql", query_config: { source: "sql" } }),
    ).toBe(false);
    expect(
      canCreateAlertFromWidget({ id: "w-1", query_config: { metrics: [] } }),
    ).toBe(true);
  });

  it("maps system, evaluation, and annotation metrics to alert metric types", () => {
    expect(
      mapWidgetMetricToAlertPrefill({ id: "latency", type: "system_metric" }),
    ).toEqual({ metricType: "span_response_time", metric: "" });

    expect(
      mapWidgetMetricToAlertPrefill({ id: "error_rate", type: "system_metric" }),
    ).toEqual({ metricType: "llm_api_failure_rates", metric: "" });

    expect(
      mapWidgetMetricToAlertPrefill({ id: "cost", type: "system_metric" }),
    ).toEqual({ metricType: "daily_cost", metric: "" });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "total_tokens",
        type: "system_metric",
      }),
    ).toEqual({ metricType: "token_usage", metric: "" });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "eval-1",
        name: "Tone Check",
        display_name: "Tone Check",
        type: "eval_metric",
      }),
    ).toEqual({ metricType: "evaluation_metrics", metric: "Tone Check" });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "lbl-1",
        name: "Helpfulness",
        type: "annotation_metric",
      }),
    ).toEqual({ metricType: "annotation_score", metric: "" });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "trace_count",
        type: "system_metric",
      }),
    ).toEqual({ metricType: "", metric: "" });
  });

  it("resolves a single project id and leaves multi-project widgets unset", () => {
    expect(
      extractWidgetAlertProject({
        query_config: { project_ids: ["proj-42"] },
      }),
    ).toBe("proj-42");

    expect(
      extractWidgetAlertProject({
        query_config: { project_ids: ["proj-1", "proj-2"] },
      }),
    ).toBe("");

    expect(
      extractWidgetAlertProject(
        { query_config: {} },
        { project_id: "dash-proj-1" },
      ),
    ).toBe("dash-proj-1");
  });

  it("extracts observation_type and span_attributes_filters from widget and metric filters", () => {
    const widget = {
      query_config: {
        metrics: [
          {
            id: "latency",
            type: "system_metric",
            filters: [
              {
                column_id: "span.kind",
                filter_config: {
                  filter_type: "text",
                  filter_op: "equals",
                  filter_value: ["LLM", "CHAIN"],
                },
              },
            ],
          },
        ],
        filters: [
          {
            column_id: "attributes.env",
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: "prod",
              col_type: "SPAN_ATTRIBUTE",
            },
          },
          {
            column_id: "model",
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: "gpt-4o",
              col_type: "SYSTEM",
            },
          },
        ],
      },
    };

    expect(extractWidgetAlertFilters(widget)).toEqual({
      observation_type: ["LLM", "CHAIN"],
      span_attributes_filters: [
        {
          column_id: "attributes.env",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: "prod",
            col_type: "SPAN_ATTRIBUTE",
          },
        },
      ],
    });
  });

  it("builds a pre-filled alert creation URL with metric, project, name, and filters", () => {
    const url = buildWidgetAlertCreateUrl({
      id: "w-1",
      name: "P95 Latency",
      query_config: {
        project_ids: ["proj-9"],
        metrics: [{ id: "latency", type: "system_metric" }],
        filters: [
          {
            column_id: "observation_type",
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: "LLM",
            },
          },
        ],
      },
    });

    const parsed = new URL(url, "https://app.example.com");
    expect(parsed.pathname).toBe("/dashboard/alerts");
    expect(parsed.searchParams.get("create")).toBe("1");
    expect(parsed.searchParams.get("metric_type")).toBe("span_response_time");
    expect(parsed.searchParams.get("project")).toBe("proj-9");
    expect(parsed.searchParams.get("name")).toBe("P95 Latency alert");
    expect(JSON.parse(parsed.searchParams.get("filters"))).toEqual({
      observation_type: ["LLM"],
    });
  });
});
