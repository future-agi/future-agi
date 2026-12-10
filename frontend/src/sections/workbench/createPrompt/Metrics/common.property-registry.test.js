import { describe, expect, it, vi } from "vitest";

vi.hoisted(() => {
  const values = new Map();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key) => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, String(value)),
      removeItem: (key) => values.delete(key),
      clear: () => values.clear(),
    },
  });
});

import {
  buildFilterDefinitions,
  getMetricsListColumnDefs,
  normalizeFilters,
} from "./common";
import IPOPCell from "src/sections/projects/LLMTracing/Renderers/IPOPCell";
import CustomTraceRenderer from "src/sections/projects/LLMTracing/Renderers/CustomTraceRenderer";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";

describe("prompt metric property registry definitions", () => {
  it("retains the registry identity separately from the native column id", () => {
    const [definition] = buildFilterDefinitions([
      {
        id: "prompt_template_version",
        name: "Versions",
        property_id: "system_attribute:prompts:prompt_template_version",
        property_kind: "system_attribute",
        property_source: "prompts",
      },
    ]);

    expect(definition).toMatchObject({
      propertyId: "prompt_template_version",
      registryId: "system_attribute:prompts:prompt_template_version",
      propertyKind: "system_attribute",
      propertySource: "prompts",
    });
  });

  it("keeps one eval-config identity for choice-specific native columns", () => {
    const definitions = buildFilterDefinitions([
      {
        id: "config-id**good",
        name: "Good (Quality)",
        property_id: "eval_config:config-id",
        property_kind: "eval_config",
        property_source: "traces",
      },
      {
        id: "config-id**bad",
        name: "Bad (Quality)",
        property_id: "eval_config:config-id",
        property_kind: "eval_config",
        property_source: "traces",
      },
    ]);

    expect(definitions.map((definition) => definition.propertyId)).toEqual([
      "config-id**good",
      "config-id**bad",
    ]);
    expect(definitions.map((definition) => definition.registryId)).toEqual([
      "eval_config:config-id",
      "eval_config:config-id",
    ]);
  });

  it("normalizes snake-case linked-span eval output types", () => {
    const [group] = buildFilterDefinitions([
      {
        id: "score-id",
        name: "Quality",
        group_by: "Evaluation Metrics",
        output_type: "score",
        property_kind: "eval_config",
      },
      {
        id: "pass-id",
        name: "Grounded",
        group_by: "Evaluation Metrics",
        output_type: "Pass/Fail",
        property_kind: "eval_config",
      },
      {
        id: "choice-id",
        name: "Tone",
        group_by: "Evaluation Metrics",
        output_type: "choices",
        choices: ["helpful", "unhelpful"],
        property_kind: "eval_config",
      },
    ]);

    expect(group.propertyName).toBe("Evaluation Metrics");
    expect(group.dependents.map((item) => item.filterType.type)).toEqual([
      "number",
      "boolean",
      "option",
    ]);
    expect(group.dependents[2]).toMatchObject({
      multiSelect: true,
      filterType: {
        options: [
          { label: "helpful", value: "helpful" },
          { label: "unhelpful", value: "unhelpful" },
        ],
      },
    });
  });

  it("uses numeric request filters for aggregate eval choices and trace counts", () => {
    const definitions = buildFilterDefinitions(
      [
        {
          id: "unique_traces",
          name: "No. of traces",
          property_kind: "system_attribute",
          filter_type: "number",
          supported_filter_ops: ["equals", "greater_than"],
        },
        {
          id: "config-id**good",
          name: "Good (Quality)",
          group_by: "Evaluation Metrics",
          output_type: "choices",
          property_kind: "eval_config",
          filter_type: "number",
          supported_filter_ops: ["equals", "between"],
        },
      ],
      true,
    );

    expect(definitions[0]).toMatchObject({
      propertyId: "unique_traces",
      filterType: { type: "number" },
      overrideOperators: [
        { label: "Equals", value: "equals" },
        { label: "Greater Than", value: "greater_than" },
      ],
    });
    expect(definitions[1].dependents[0].filterType.type).toBe("number");

    expect(
      normalizeFilters([
        {
          column_id: "unique_traces",
          filter_config: {
            filter_type: "number",
            filter_op: "equals",
            filter_value: ["12", ""],
          },
        },
        {
          column_id: "config-id**good",
          filter_config: {
            filter_type: "number",
            filter_op: "greater_than",
            filter_value: ["75", ""],
          },
        },
      ]),
    ).toEqual([
      {
        column_id: "unique_traces",
        filter_config: {
          filter_type: "number",
          filter_op: "equals",
          filter_value: 12,
        },
      },
      {
        column_id: "config-id**good",
        filter_config: {
          filter_type: "number",
          filter_op: "greater_than",
          filter_value: 75,
        },
      },
    ]);
  });

  it("limits UUID operators to the backend-published exact-match set", () => {
    const [definition] = buildFilterDefinitions([
      {
        id: "trace_id",
        name: "Trace Id",
        property_kind: "system_attribute",
        filter_type: "text",
        supported_filter_ops: ["equals", "not_equals"],
      },
    ]);

    expect(definition.showOperator).toBe(true);
    expect(
      definition.overrideOperators.map((operator) => operator.value),
    ).toEqual(["equals", "not_equals"]);
  });
});

describe("prompt metric input/output cells with content_unavailable", () => {
  const column = (id) => ({ id, name: id, is_visible: true });

  // AG Grid hands the selector the column's own colDef. Pass only its
  // `context`, so the column must be read from context.sourceColumn.
  const select = (colDef, value, data) =>
    colDef.cellRendererSelector({
      value,
      data,
      colDef: { context: colDef.context },
    });

  // A trace whose full input could not be read: `input` holds only the
  // stored preview and the backend lists the side in `content_unavailable`.
  const PREVIEW = "[preview] the first 200 characters";
  const FLAGGED = Object.freeze({
    trace_id: "t-1",
    input: PREVIEW,
    output: "",
    content_unavailable: Object.freeze(["input"]),
  });

  const MARKER_CELL = { component: IPOPCell, params: { subject: "trace" } };

  it("routes a flagged input to IPOPCell, even when its preview is empty", () => {
    const input = getMetricsListColumnDefs(column("input"));

    expect(select(input, PREVIEW, FLAGGED)).toEqual(MARKER_CELL);
    expect(select(input, "", FLAGGED)).toEqual(MARKER_CELL);
    expect(select(input, null, FLAGGED)).toEqual(MARKER_CELL);
  });

  it("reads the column from context for unflagged input and output", () => {
    const input = getMetricsListColumnDefs(column("input"));
    const output = getMetricsListColumnDefs(column("output"));

    expect(select(input, "hello", { input: "hello" })).toEqual(MARKER_CELL);
    expect(select(input, "", { input: "" })).toBeNull();

    // The flagged input does not affect the output side of the same row.
    expect(select(output, "", FLAGGED)).toBeNull();
    expect(select(output, "done", FLAGGED)).toEqual(MARKER_CELL);
  });

  it("leaves other columns of a flagged row unchanged", () => {
    const model = getMetricsListColumnDefs(column("model"));

    expect(select(model, "gpt-4.1", FLAGGED)).toEqual({
      component: CustomTraceRenderer,
    });
    expect(select(model, "", FLAGGED)).toBeNull();
    expect(model.tooltipValueGetter).toBeUndefined();
  });

  it("hands the tooltip the marker, never the preview", () => {
    const input = getMetricsListColumnDefs(column("input"));
    expect(input.tooltipComponentParams).toEqual({ subject: "trace" });

    for (const value of [PREVIEW, JSON.stringify({ a: 1 }), "", null]) {
      const tooltip = input.tooltipValueGetter({ value, data: FLAGGED });
      expect(tooltip).toBe(CONTENT_UNAVAILABLE_VALUE);
      expect(tooltip).not.toBe(PREVIEW);
    }

    expect(
      input.tooltipValueGetter({ value: "hello", data: { input: "hello" } }),
    ).toBe("hello");
    const json = '{"a":1}';
    expect(
      input.tooltipValueGetter({ value: json, data: { input: json } }),
    ).toEqual({ a: 1 });
    expect(
      input.tooltipValueGetter({ value: "", data: { input: "" } }),
    ).toBeNull();
  });
});
