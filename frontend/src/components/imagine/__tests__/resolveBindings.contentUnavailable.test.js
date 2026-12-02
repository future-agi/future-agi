import { describe, expect, it } from "vitest";
import { resolveBindings } from "../resolveBindings";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";

// Trace-detail entries as the trace drawer passes them to the Imagine tab.
// An items_v1 span whose side could not be rebuilt lists it under
// `content_unavailable`; its text there is only the stored preview.
const traceData = (rootMarker, childMarker) => ({
  spans: [
    {
      observation_span: {
        id: "root",
        name: "agent",
        observation_type: "chain",
        latency_ms: 1200,
        input: "What is the refund pol",
        output: "Refunds are issued within 5 days.",
        span_attributes: { "input.value": "What is the refund pol" },
        ...(rootMarker && { content_unavailable: rootMarker }),
      },
      children: [
        {
          observation_span: {
            id: "child",
            name: "llm",
            observation_type: "llm",
            latency_ms: 800,
            input: '{"x": 10, "y": 20}',
            output: "Refunds are iss",
            ...(childMarker && { content_unavailable: childMarker }),
          },
          children: [],
        },
      ],
    },
  ],
  summary: { totalSpans: 2 },
});

const keyValue = {
  id: "kv",
  type: "key_value",
  dataBinding: {
    items: [
      { key: "Input", valuePath: "rootSpan.input", format: "truncate:80" },
      { key: "Input value", valuePath: "rootSpan.span_attributes.input.value" },
      { key: "Output", valuePath: "rootSpan.output" },
      { key: "Name", valuePath: "rootSpan.name" },
    ],
  },
};

const table = {
  id: "table",
  type: "data_table",
  dataBinding: {
    rowsFromSpans: true,
    columns: [
      { field: "name" },
      { field: "input" },
      { field: "output" },
    ],
  },
};

describe("resolveBindings content_unavailable", () => {
  it("unit: binds the unavailable value, never the preview, and marks the widget", () => {
    const [kv] = resolveBindings([keyValue], traceData(["input"]));
    expect(kv.config.items.map((item) => item.value)).toEqual([
      CONTENT_UNAVAILABLE_VALUE,
      CONTENT_UNAVAILABLE_VALUE,
      "Refunds are issued within 5 days.",
      "agent",
    ]);
    expect(kv.contentUnavailable).toEqual(["input"]);
    expect(JSON.stringify(kv.config)).not.toContain("What is the refund pol");
  });

  it("unit: marks a per-span table cell only for the marked span's side", () => {
    const [resolved] = resolveBindings([table], traceData(null, ["output"]));
    expect(resolved.config.rows).toEqual([
      {
        name: "agent",
        input: "What is the refund pol",
        output: "Refunds are issued within 5 days.",
      },
      {
        name: "llm",
        input: '{"x": 10, "y": 20}',
        output: CONTENT_UNAVAILABLE_VALUE,
      },
    ]);
    expect(resolved.contentUnavailable).toEqual(["output"]);
  });

  it("unit: does not take click coordinates from a preview-only input", () => {
    const screenshot = {
      id: "shot",
      type: "screenshot_annotated",
      dataBinding: { clicksFromSpans: { filterType: "llm" } },
    };
    const [marked] = resolveBindings([screenshot], traceData(null, ["input"]));
    expect(marked.config.clicks).toEqual([]);
    expect(marked.contentUnavailable).toEqual(["input"]);

    const [inline] = resolveBindings([screenshot], traceData(null, null));
    expect(inline.config.clicks).toHaveLength(1);
    expect(inline.config.clicks[0]).toMatchObject({ x: 10, y: 20 });
    expect(inline.contentUnavailable).toBeUndefined();
  });

  it("unit: inline spans resolve exactly as before, with no marker", () => {
    const [kv, resolvedTable] = resolveBindings(
      [keyValue, table],
      traceData(null, null),
    );
    expect(kv.config.items.map((item) => item.value)).toEqual([
      "What is the refund pol",
      // A flat dotted attribute key never resolved through a dotted path.
      "—",
      "Refunds are issued within 5 days.",
      "agent",
    ]);
    expect(kv.contentUnavailable).toBeUndefined();
    expect(resolvedTable.config.rows[1].output).toBe("Refunds are iss");
    expect(resolvedTable.contentUnavailable).toBeUndefined();
  });

  it("unit: leaves the saved widget untouched", () => {
    const saved = JSON.parse(JSON.stringify(keyValue));
    resolveBindings([saved], traceData(["input"]));
    expect(saved).toEqual(keyValue);
  });
});
