import { describe, expect, it } from "vitest";

import { resolveBindings } from "../resolveBindings";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";

// When the backend could not read a span side in full it lists the side in
// `content_unavailable`; the side's field then holds only a stored, shortened
// preview, which bound widgets must never show as the content.
const PREVIEW = "What is the refund pol";
const FULL_OUTPUT = "Refunds are issued within 5 days.";
const CHILD_OUTPUT = "Refunds are iss";

const traceData = (rootMarker, childMarker) => {
  const childEntry = {
    observation_span: {
      id: "child",
      name: "llm",
      observation_type: "llm",
      latency_ms: 800,
      input: '{"x": 10, "y": 20}',
      output: CHILD_OUTPUT,
      ...(childMarker && { content_unavailable: childMarker }),
    },
    children: [],
  };
  const rootEntry = {
    observation_span: {
      id: "root",
      name: "agent",
      observation_type: "chain",
      latency_ms: 1200,
      input: PREVIEW,
      output: FULL_OUTPUT,
      span_attributes: { "input.value": PREVIEW },
      ...(rootMarker && { content_unavailable: rootMarker }),
    },
    children: [childEntry],
  };
  return { spans: [rootEntry], summary: { totalSpans: 2 } };
};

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
      { field: "name", headerName: "Span" },
      { field: "input", headerName: "Input" },
      { field: "output", headerName: "Output" },
    ],
  },
};

const screenshot = {
  id: "clicks",
  type: "screenshot_annotated",
  dataBinding: { clicksFromSpans: { filterType: "llm" } },
};

const metric = (id, compute) => ({
  id,
  type: "metric_card",
  dataBinding: { compute },
});

const itemValues = (widget) => widget.config.items.map((item) => item.value);

describe("resolveBindings content_unavailable", () => {
  it("unit: binds the unavailable value, never the preview, and marks the widget", () => {
    const [kv] = resolveBindings([keyValue], traceData(["input"]));

    expect(itemValues(kv)).toEqual([
      CONTENT_UNAVAILABLE_VALUE,
      CONTENT_UNAVAILABLE_VALUE,
      FULL_OUTPUT,
      "agent",
    ]);
    expect(kv.contentUnavailable).toEqual(["input"]);
    expect(JSON.stringify(kv.config)).not.toContain(PREVIEW);
  });

  it("unit: marks a per-span table cell only for the marked span's side", () => {
    const [tbl] = resolveBindings([table], traceData(undefined, ["output"]));

    expect(tbl.config.rows).toEqual([
      { name: "agent", input: PREVIEW, output: FULL_OUTPUT },
      {
        name: "llm",
        input: '{"x": 10, "y": 20}',
        output: CONTENT_UNAVAILABLE_VALUE,
      },
    ]);
    expect(tbl.contentUnavailable).toEqual(["output"]);
  });

  it("unit: does not take click coordinates from a preview-only input", () => {
    const [marked] = resolveBindings(
      [screenshot],
      traceData(undefined, ["input"]),
    );
    expect(marked.config.clicks).toEqual([]);
    expect(marked.contentUnavailable).toEqual(["input"]);

    const [inline] = resolveBindings([screenshot], traceData());
    expect(inline.config.clicks).toHaveLength(1);
    expect(inline.config.clicks[0]).toMatchObject({ x: 10, y: 20 });
    expect(inline.contentUnavailable).toBeUndefined();
  });

  it("unit: inline spans resolve exactly as before, with no marker", () => {
    const [kv, tbl] = resolveBindings([keyValue, table], traceData());

    expect(itemValues(kv)).toEqual([
      PREVIEW,
      // A flat dotted attribute key ("input.value") never resolved through a
      // dotted path.
      "—",
      FULL_OUTPUT,
      "agent",
    ]);
    expect(kv.contentUnavailable).toBeUndefined();
    expect(kv).not.toHaveProperty("contentUnavailable");
    expect(tbl.contentUnavailable).toBeUndefined();
    expect(tbl.config.rows[1].output).toBe(CHILD_OUTPUT);
  });

  it("unit: leaves the saved widget untouched", () => {
    const savedCopy = JSON.parse(JSON.stringify(keyValue));
    const data = traceData(["input"]);
    const dataCopy = JSON.parse(JSON.stringify(data));

    const [kv] = resolveBindings([keyValue], data);

    expect(kv.contentUnavailable).toEqual(["input"]);
    expect(keyValue).toEqual(savedCopy);
    expect(data).toEqual(dataCopy);
  });

  it("unit: keeps input metadata readable when the input is marked", () => {
    const data = {
      spans: [
        {
          observation_span: {
            id: "root",
            name: "agent",
            input: PREVIEW,
            span_attributes: {
              input: { mime_type: "text/plain", value: PREVIEW },
            },
            content_unavailable: ["input"],
          },
          children: [],
        },
      ],
    };
    const mimeType = {
      id: "mime",
      type: "key_value",
      dataBinding: {
        items: [
          {
            key: "Type",
            valuePath: "rootSpan.span_attributes.input.mime_type",
          },
        ],
      },
    };
    const inputValue = {
      id: "value",
      type: "key_value",
      dataBinding: {
        items: [
          { key: "Input", valuePath: "rootSpan.span_attributes.input.value" },
        ],
      },
    };

    const [mime, value] = resolveBindings([mimeType, inputValue], data);

    expect(itemValues(mime)).toEqual(["text/plain"]);
    expect(mime.contentUnavailable).toBeUndefined();
    expect(itemValues(value)).toEqual([CONTENT_UNAVAILABLE_VALUE]);
    expect(value.contentUnavailable).toEqual(["input"]);
  });

  it("unit: marks computed metrics that read an unavailable side", () => {
    const [count, filtered, control] = resolveBindings(
      [
        metric("outputs", "count(spans.output)"),
        // The marked child's preview equals the filter: it must not match.
        metric("filtered", `sum(spans.latency_ms, output=${CHILD_OUTPUT})`),
        metric("latency", "max(spans.latency_ms)"),
      ],
      traceData(undefined, ["output"]),
    );

    expect(count.contentUnavailable).toEqual(["output"]);
    // No span matches, so the aggregate has no value ("—"), not the child's.
    expect(filtered.config.value).toBe("—");
    expect(filtered.contentUnavailable).toEqual(["output"]);
    expect(control.config.value).toBe("1200");
    expect(control.contentUnavailable).toBeUndefined();
  });

  it("unit: redacts listed sides inside an object a path stops at", () => {
    const withTrace = (marker) => ({
      ...traceData(marker),
      trace: {
        id: "trace",
        input: PREVIEW,
        output: FULL_OUTPUT,
        ...(marker && { content_unavailable: marker }),
      },
    });
    const objects = {
      id: "objects",
      type: "key_value",
      dataBinding: {
        items: [
          { key: "Root", valuePath: "rootSpan", format: "truncate:500" },
          {
            key: "Attributes",
            valuePath: "rootSpan.span_attributes",
            format: "truncate:500",
          },
          { key: "Trace", valuePath: "trace", format: "truncate:500" },
        ],
      },
    };
    const card = {
      id: "card",
      type: "metric_card",
      dataBinding: {
        valuePath: "rootSpan.name",
        subtitlePath: "rootSpan",
        subtitleFormat: "truncate:500",
      },
    };
    const data = withTrace(["input"]);
    const dataCopy = JSON.parse(JSON.stringify(data));

    const [kv, metricCard] = resolveBindings([objects, card], data);

    const [root, attributes, trace] = itemValues(kv);
    expect(JSON.parse(root)).toMatchObject({
      name: "agent",
      input: CONTENT_UNAVAILABLE_VALUE,
      output: FULL_OUTPUT,
      span_attributes: { "input.value": CONTENT_UNAVAILABLE_VALUE },
    });
    expect(attributes).toBe(
      JSON.stringify({ "input.value": CONTENT_UNAVAILABLE_VALUE }),
    );
    expect(JSON.parse(trace)).toEqual({
      id: "trace",
      input: CONTENT_UNAVAILABLE_VALUE,
      output: FULL_OUTPUT,
      content_unavailable: ["input"],
    });
    expect(JSON.stringify(kv.config)).not.toContain(PREVIEW);
    expect(kv.contentUnavailable).toEqual(["input"]);

    expect(metricCard.config.value).toBe("agent");
    expect(JSON.parse(metricCard.config.subtitle)).toMatchObject({
      input: CONTENT_UNAVAILABLE_VALUE,
      output: FULL_OUTPUT,
    });
    expect(JSON.stringify(metricCard.config)).not.toContain(PREVIEW);
    expect(metricCard.contentUnavailable).toEqual(["input"]);

    expect(data).toEqual(dataCopy);

    const [inline] = resolveBindings([objects], withTrace());
    const [inlineRoot, inlineAttributes, inlineTrace] = itemValues(inline);
    expect(JSON.parse(inlineRoot).input).toBe(PREVIEW);
    expect(inlineAttributes).toBe(JSON.stringify({ "input.value": PREVIEW }));
    expect(JSON.parse(inlineTrace).input).toBe(PREVIEW);
    expect(inline.contentUnavailable).toBeUndefined();
  });

  it("unit: redacts a table cell that holds a marked span's attributes", () => {
    const attributesTable = {
      id: "attributes",
      type: "data_table",
      dataBinding: {
        rowsFromSpans: true,
        columns: [
          { field: "name", headerName: "Span" },
          { field: "span_attributes", headerName: "Attributes" },
        ],
      },
    };

    const [tbl] = resolveBindings([attributesTable], traceData(["input"]));

    expect(tbl.config.rows).toEqual([
      {
        name: "agent",
        span_attributes: { "input.value": CONTENT_UNAVAILABLE_VALUE },
      },
      { name: "llm", span_attributes: "—" },
    ]);
    expect(tbl.contentUnavailable).toEqual(["input"]);
  });

  it("unit: redacts a chart category that holds a marked span's attributes", () => {
    const chart = {
      id: "chart",
      type: "bar_chart",
      dataBinding: {
        seriesFromSpans: [{ name: "Latency", valuePath: "latency_ms" }],
        categoryPath: "span_attributes",
      },
    };

    const [bar] = resolveBindings([chart], traceData(["input"]));

    expect(bar.config.categories).toEqual([
      { "input.value": CONTENT_UNAVAILABLE_VALUE },
      "unknown",
    ]);
    expect(bar.config.series).toEqual([
      { name: "Latency", data: [1200, 800] },
    ]);
    expect(bar.contentUnavailable).toEqual(["input"]);
  });

  it("unit: ignores content_unavailable keys nested inside span content or attributes", () => {
    const data = {
      spans: [
        {
          observation_span: {
            id: "root",
            name: "agent",
            input: {
              content_unavailable: ["input"],
              input: "user prompt payload",
            },
            output: {
              content_unavailable: ["output"],
              output: "model reply payload",
            },
            span_attributes: {
              content_unavailable: ["input"],
              input: "attribute input value",
              nested: {
                content_unavailable: ["output"],
                output: "nested attribute output",
              },
            },
          },
          children: [],
        },
      ],
      trace: {
        id: "trace-1",
        metadata: {
          content_unavailable: ["output"],
          output: "trace metadata value",
        },
      },
    };

    const kvWidget = {
      id: "spoof-kv",
      type: "key_value",
      dataBinding: {
        items: [
          { key: "Input", valuePath: "rootSpan.input.input" },
          { key: "Output", valuePath: "rootSpan.output.output" },
          { key: "Attr", valuePath: "rootSpan.span_attributes.input" },
          {
            key: "NestedAttr",
            valuePath: "rootSpan.span_attributes.nested.output",
          },
          { key: "AttrObj", valuePath: "rootSpan.span_attributes" },
          { key: "Meta", valuePath: "trace.metadata.output" },
        ],
      },
    };

    const [kv, tbl] = resolveBindings([kvWidget, table], data);

    expect(itemValues(kv)).toEqual([
      "user prompt payload",
      "model reply payload",
      "attribute input value",
      "nested attribute output",
      JSON.stringify(data.spans[0].observation_span.span_attributes),
      "trace metadata value",
    ]);
    expect(kv.contentUnavailable).toBeUndefined();
    expect(tbl.contentUnavailable).toBeUndefined();
    expect(tbl.config.rows[0].input).toEqual({
      content_unavailable: ["input"],
      input: "user prompt payload",
    });
    expect(tbl.config.rows[0].output).toEqual({
      content_unavailable: ["output"],
      output: "model reply payload",
    });
  });
});
