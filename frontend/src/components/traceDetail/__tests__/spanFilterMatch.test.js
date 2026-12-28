import { describe, expect, it } from "vitest";
import {
  isActiveSpanFilter,
  resolveSpanField,
  spanMatchesFilter,
  splitSpanFilters,
} from "../spanFilterMatch";

const llmSpan = {
  id: "s1",
  trace: "t1",
  name: "chat-completion",
  observation_type: "llm",
  status: "OK",
  model: "gpt-4o",
  provider: "openai",
  cost: 0.05,
  latency_ms: 420,
  total_tokens: 150,
  prompt_tokens: 100,
  completion_tokens: 50,
  tags: ["prod", "v2"],
  span_attributes: {
    status: "custom-attr-status",
    "custom.flag": true,
    "custom.score": 1,
    "custom.items": ["abc", "def"],
  },
};

const toolSpan = {
  id: "s2",
  trace: "t1",
  name: "lookup-weather",
  observation_type: "tool",
  status: "ERROR",
  model: null,
  provider: null,
  cost: 0,
  latency_ms: 35,
  total_tokens: 0,
  prompt_tokens: 0,
  completion_tokens: 0,
  tags: [],
  span_attributes: {},
};

describe("spanFilterMatch", () => {
  it("matches panel snake_case, catalog, and legacy camelCase field ids", () => {
    expect(
      spanMatchesFilter(llmSpan, {
        field: "node_type",
        operator: "in",
        value: ["llm"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(toolSpan, {
        field: "node_type",
        operator: "in",
        value: ["llm"],
      }),
    ).toBe(false);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "span_name",
        operator: "equals",
        value: "chat-completion",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "span_id",
        operator: "in",
        value: ["s1"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "trace_id",
        operator: "in",
        value: ["t1"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "tag",
        operator: "in",
        value: ["prod"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "latency",
        operator: "greater_than",
        value: [100],
        fieldType: "number",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "latency_ms",
        operator: "between",
        value: [400, 500],
        fieldType: "float",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "tokens",
        operator: "greater_than_or_equal",
        value: [150],
        fieldType: "integer",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "input_tokens",
        operator: "less_than_or_equal",
        value: [100],
        fieldType: "number",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "output_tokens",
        operator: "less_than",
        value: [60],
        fieldType: "number",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "nodeType",
        operator: "is",
        value: ["llm"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "traceName",
        operator: "is",
        value: ["chat-completion"],
      }),
    ).toBe(true);
  });

  it("handles negative, substring, prefix/suffix, range, null, boolean, and array ops", () => {
    expect(
      spanMatchesFilter(llmSpan, {
        field: "model",
        operator: "not_in",
        value: ["gpt-4o"],
      }),
    ).toBe(false);
    expect(
      spanMatchesFilter(toolSpan, {
        field: "model",
        operator: "not_in",
        value: ["gpt-4o"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "tag",
        operator: "not_in",
        value: ["prod"],
      }),
    ).toBe(false);
    expect(
      spanMatchesFilter(toolSpan, {
        field: "tag",
        operator: "is_null",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "tag",
        operator: "is_not_null",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "span_name",
        operator: "starts_with",
        value: ["chat"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "span_name",
        operator: "ends_with",
        value: ["completion"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "span_name",
        operator: "contains",
        value: ["comp"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "span_name",
        operator: "not_contains",
        value: ["weather"],
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "latency_ms",
        operator: "not_between",
        value: [10, 100],
        fieldType: "number",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "custom.flag",
        operator: "equals",
        value: true,
        apiColType: "SPAN_ATTRIBUTE",
        fieldType: "boolean",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "custom.score",
        operator: "in",
        value: ["1.0"],
        apiColType: "SPAN_ATTRIBUTE",
        fieldType: "number",
      }),
    ).toBe(true);
    // Array contains uses exact item membership, not substring
    expect(
      spanMatchesFilter(llmSpan, {
        field: "custom.items",
        operator: "contains",
        value: ["a"],
        apiColType: "SPAN_ATTRIBUTE",
        fieldType: "array",
      }),
    ).toBe(false);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "custom.items",
        operator: "contains",
        value: ["abc"],
        apiColType: "SPAN_ATTRIBUTE",
        fieldType: "array",
      }),
    ).toBe(true);
    // Unknown operator never falls back to equality
    expect(
      spanMatchesFilter(llmSpan, {
        field: "model",
        operator: "future_op",
        value: ["other-model"],
      }),
    ).toBe(true);
  });

  it("checks column type before field name so SPAN_ATTRIBUTE never reads span columns", () => {
    expect(
      spanMatchesFilter(llmSpan, {
        field: "status",
        operator: "in",
        value: ["custom-attr-status"],
        apiColType: "SPAN_ATTRIBUTE",
      }),
    ).toBe(true);
    expect(
      spanMatchesFilter(llmSpan, {
        field: "status",
        operator: "in",
        value: ["OK"],
        apiColType: "SPAN_ATTRIBUTE",
      }),
    ).toBe(false);
  });

  it("classifies unsupported rows (eval, annotation, annotator, map, date, service_name) as notApplied", () => {
    const rows = [
      { field: "node_type", operator: "in", value: ["llm"] },
      {
        field: "eval_1",
        operator: "in",
        value: ["pass"],
        apiColType: "EVAL_METRIC",
      },
      {
        field: "ann_1",
        operator: "in",
        value: ["good"],
        apiColType: "ANNOTATION",
      },
      {
        field: "annotator",
        operator: "in",
        value: ["u1"],
        fieldType: "annotator",
        apiColType: "SYSTEM_METRIC",
      },
      {
        field: "meta",
        operator: "contains",
        value: { k: "v" },
        fieldType: "map",
        apiColType: "SPAN_ATTRIBUTE",
      },
      {
        field: "obj",
        operator: "contains",
        value: { k: "v" },
        fieldType: "object",
        apiColType: "SPAN_ATTRIBUTE",
      },
      {
        field: "start_time",
        operator: "after",
        value: ["2026-01-01"],
        fieldType: "date",
      },
      {
        field: "ts",
        operator: "after",
        value: ["2026-01-01"],
        fieldType: "datetime",
        apiColType: "SPAN_ATTRIBUTE",
      },
      { field: "service_name", operator: "in", value: ["chat"] },
      { field: "tag", operator: "is_null" },
    ];

    const { applied, notApplied } = splitSpanFilters(rows);
    expect(applied.map((r) => r.field)).toEqual(["node_type", "tag"]);
    expect(notApplied.map((r) => r.field)).toEqual([
      "eval_1",
      "ann_1",
      "annotator",
      "meta",
      "obj",
      "start_time",
      "ts",
      "service_name",
    ]);
    expect(isActiveSpanFilter({ field: "tag", operator: "is_null" })).toBe(
      true,
    );
    expect(
      resolveSpanField({ field: "service_name", operator: "in", value: ["x"] }),
    ).toBeNull();
  });
});
