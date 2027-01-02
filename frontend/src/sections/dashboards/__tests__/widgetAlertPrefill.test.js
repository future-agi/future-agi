import { describe, expect, it } from "vitest";
import {
  buildWidgetAlertCreateUrl,
  canCreateAlertFromWidget,
  extractWidgetAlertFilters,
  extractWidgetAlertProject,
  mapWidgetMetricToAlertPrefill,
} from "../widgetAlertPrefill";

const EVAL_ID = "55555555-5555-4555-8555-555555555555";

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

  it("maps trace metrics and records notices for aggregation, subset, source, and label differences", () => {
    expect(
      mapWidgetMetricToAlertPrefill({
        id: "latency",
        type: "system_metric",
        aggregation: "p95",
      }),
    ).toMatchObject({
      metricType: "span_response_time",
      metric: "",
      notices: [expect.stringMatching(/Aggregation \(p95\)/)],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "error_rate",
        type: "system_metric",
      }),
    ).toMatchObject({
      metricType: "llm_api_failure_rates",
      metric: "",
      notices: [expect.stringMatching(/LLM API failure rate/)],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "cost",
        type: "system_metric",
        aggregation: "max",
      }),
    ).toMatchObject({
      metricType: "daily_cost",
      metric: "",
      notices: [expect.stringMatching(/Aggregation \(max\)/)],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "prompt_tokens",
        type: "system_metric",
      }),
    ).toMatchObject({
      metricType: "token_usage",
      metric: "",
      notices: [expect.stringMatching(/total token usage/)],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "cost",
        type: "system_metric",
        source: "datasets",
      }),
    ).toMatchObject({
      metricType: "",
      metric: "",
      notices: [expect.stringMatching(/Widget source \(datasets\)/)],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: EVAL_ID,
        name: "Tone Check",
        display_name: "Tone Check",
        type: "eval_metric",
        source: "all",
      }),
    ).toEqual({
      metricType: "evaluation_metrics",
      metric: EVAL_ID,
      notices: [],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        name: "Tone Check",
        display_name: "Tone Check",
        type: "eval_metric",
      }),
    ).toEqual({
      metricType: "evaluation_metrics",
      metric: "",
      notices: [expect.stringMatching(/could not be carried over/)],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "m0",
        name: "Tone Check",
        display_name: "Tone Check",
        type: "eval_metric",
      }),
    ).toEqual({
      metricType: "evaluation_metrics",
      metric: "",
      notices: [expect.stringMatching(/could not be carried over/)],
    });

    expect(
      mapWidgetMetricToAlertPrefill({
        id: "lbl-1",
        name: "Helpfulness",
        type: "annotation_metric",
        source: "both",
      }),
    ).toMatchObject({
      metricType: "annotation_score",
      metric: "",
      notices: [
        expect.stringMatching(/Select the feedback label \(Helpfulness\)/),
      ],
    });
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

  it("carries include span types + unary/valued attribute filters, never inverts negated span types, and reports dropped filters", () => {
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
                  filter_op: "not_equals",
                  filter_value: "llm",
                },
              },
            ],
          },
        ],
        filters: [
          {
            column_id: "observation_type",
            filter_config: {
              filter_type: "text",
              filter_op: "in",
              filter_value: ["llm", "chain"],
            },
          },
          {
            column_id: "attributes.env",
            filter_config: {
              filter_type: "text",
              filter_op: "is_set",
              filter_value: "",
              col_type: "SPAN_ATTRIBUTE",
            },
          },
          {
            column_id: "model",
            display_name: "Model",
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

    const { filters, droppedFilters } = extractWidgetAlertFilters(widget);
    expect(filters).toEqual({
      observation_type: ["llm", "chain"],
      span_attributes_filters: [
        {
          column_id: "attributes.env",
          filter_config: {
            filter_type: "text",
            filter_op: "is_not_null",
            filter_value: "",
            col_type: "SPAN_ATTRIBUTE",
          },
        },
      ],
    });
    expect(droppedFilters).toEqual(["Model", "span.kind (not_equals)"]);
  });

  it("builds a pre-filled alert creation URL with notices for multi-metric, breakdown, and dropped filters", () => {
    const url = buildWidgetAlertCreateUrl({
      id: "w-1",
      name: "P95 Latency",
      query_config: {
        project_ids: ["proj-9"],
        metrics: [
          { id: "latency", type: "system_metric", aggregation: "p95" },
          { id: "cost", type: "system_metric", aggregation: "sum" },
        ],
        breakdowns: [{ id: "model", display_name: "Model" }],
        filters: [
          {
            column_id: "observation_type",
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: "llm",
            },
          },
          {
            column_id: "model",
            display_name: "Model",
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: "gpt-4o",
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
      observation_type: ["llm"],
    });
    const notices = JSON.parse(parsed.searchParams.get("prefill_notice"));
    expect(notices).toEqual(
      expect.arrayContaining([
        expect.stringMatching(/Aggregation \(p95\)/),
        expect.stringMatching(/Only the first metric/),
        expect.stringMatching(/Breakdown \(Model\)/),
        expect.stringMatching(/Filter not carried over: Model/),
      ]),
    );
  });

  it("carries an eval widget's id, not its label, into the alert URL", () => {
    const url = buildWidgetAlertCreateUrl({
      id: "w-2",
      name: "Toxicity",
      query_config: {
        project_ids: ["proj-9"],
        metrics: [
          {
            id: EVAL_ID,
            name: "toxicity_23_Dec_2026",
            display_name: "toxicity_23_Dec_2026",
            type: "eval_metric",
          },
        ],
      },
    });

    const parsed = new URL(url, "https://app.example.com");
    expect(parsed.searchParams.get("metric_type")).toBe("evaluation_metrics");
    expect(parsed.searchParams.get("metric")).toBe(EVAL_ID);
    expect(parsed.searchParams.get("prefill_notice")).toBeNull();
  });
});
