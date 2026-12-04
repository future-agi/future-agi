import { describe, expect, it } from "vitest";

import {
  MAX_LOADED_TRACES,
  highlightSegments,
  toolCallsOf,
  type HighlightRange,
  type TraceDetailEntry,
  type TraceDetailSpan,
} from "../sessionView";

const span = (
  id: string,
  fields: Partial<TraceDetailSpan> = {},
): TraceDetailSpan => ({ id, name: id, observation_type: "span", ...fields });

const node = (
  observationSpan: TraceDetailSpan,
  children: TraceDetailEntry[] = [],
): TraceDetailEntry => ({ observation_span: observationSpan, children });

const tool = (id: string, fields: Partial<TraceDetailSpan> = {}) =>
  span(id, { observation_type: "tool", ...fields });

describe("MAX_LOADED_TRACES", () => {
  it("caps load all at 200 traces", () => {
    expect(MAX_LOADED_TRACES).toBe(200);
  });
});

describe("toolCallsOf", () => {
  it("returns [] for a missing detail or missing/empty observation_spans", () => {
    expect(toolCallsOf(undefined)).toEqual([]);
    expect(toolCallsOf(null)).toEqual([]);
    expect(toolCallsOf({})).toEqual([]);
    expect(toolCallsOf({ observation_spans: null })).toEqual([]);
    expect(toolCallsOf({ observation_spans: [] })).toEqual([]);
  });

  it("finds tool spans nested at any depth and in orphan roots", () => {
    const detail = {
      observation_spans: [
        node(span("root"), [
          node(span("llm", { observation_type: "llm" }), [
            node(tool("deep-tool")),
          ]),
          node(tool("child-tool")),
        ]),
        // An orphan span sits beside the root, as the backend appends it.
        node(tool("orphan-tool")),
      ],
    };
    expect(toolCallsOf(detail).map((c) => c.spanId)).toEqual([
      "deep-tool",
      "child-tool",
      "orphan-tool",
    ]);
  });

  it("drops non-tool spans", () => {
    const detail = {
      observation_spans: [
        node(span("root", { observation_type: "agent" }), [
          node(span("llm", { observation_type: "llm" })),
          node(span("retriever", { observation_type: "retriever" })),
        ]),
      ],
    };
    expect(toolCallsOf(detail)).toEqual([]);
  });

  it("orders by start time, with untimed spans after, in walk order", () => {
    const detail = {
      observation_spans: [
        node(span("root"), [
          node(tool("untimed-a")),
          node(tool("late", { start_time: "2026-12-01T10:00:03Z" })),
          node(tool("untimed-b", { start_time: null })),
          node(tool("early", { start_time: "2026-12-01T10:00:01Z" })),
        ]),
      ],
    };
    expect(toolCallsOf(detail).map((c) => c.spanId)).toEqual([
      "early",
      "late",
      "untimed-a",
      "untimed-b",
    ]);
  });

  it("names a tool by its span name, else 'tool'", () => {
    const detail = {
      observation_spans: [
        node(span("root"), [
          node(tool("a", { name: "lookup_order" })),
          node(tool("b", { name: "" })),
          node(tool("c", { name: null })),
        ]),
      ],
    };
    expect(toolCallsOf(detail).map((c) => c.name)).toEqual([
      "lookup_order",
      "tool",
      "tool",
    ]);
  });

  it("maps input to arguments: null becomes '', strings and objects pass", () => {
    const args = { order_id: "o-1" };
    const detail = {
      observation_spans: [
        node(span("root"), [
          node(tool("null-input", { input: null })),
          node(tool("no-input")),
          node(tool("string-input", { input: "raw text" })),
          node(tool("object-input", { input: args })),
          node(tool("number-input", { input: 42 })),
        ]),
      ],
    };
    const calls = toolCallsOf(detail);
    expect(calls.map((c) => c.arguments)).toEqual([
      "",
      "",
      "raw text",
      args,
      "42",
    ]);
    // Objects pass through as is, not as a copy or a string.
    expect(calls[3].arguments).toBe(args);
  });

  it("maps output to result: no output means no result", () => {
    const result = { status: "shipped" };
    const detail = {
      observation_spans: [
        node(span("root"), [
          // The backend sends "" for a span with no output.
          node(tool("no-output", { output: "" })),
          node(tool("blank-output", { output: "  \n\t " })),
          node(tool("null-output", { output: null })),
          node(tool("missing-output")),
          node(tool("string-output", { output: "done" })),
          node(tool("padded-output", { output: " done " })),
          node(tool("object-output", { output: result })),
          node(tool("bool-output", { output: false })),
        ]),
      ],
    };
    const calls = toolCallsOf(detail);
    expect(calls.map((c) => c.result)).toEqual([
      null,
      null,
      null,
      null,
      "done",
      " done ",
      result,
      "false",
    ]);
    expect(calls[6].result).toBe(result);
  });
});

describe("highlightSegments", () => {
  const join = (text: string, ranges: HighlightRange[]) =>
    highlightSegments(text, ranges)
      .map((s) => s.text)
      .join("");

  it("returns the text as one plain segment without ranges", () => {
    expect(highlightSegments("hello world", [])).toEqual([
      { text: "hello world", matchIndex: null },
    ]);
  });

  it("returns no segments for empty text", () => {
    expect(highlightSegments("", [])).toEqual([]);
  });

  it("alternates plain and match segments with global match indexes", () => {
    const text = "Find the refund, then the Refund total";
    const ranges: HighlightRange[] = [
      { start: 9, end: 15, index: 4 },
      { start: 26, end: 32, index: 5 },
    ];
    expect(highlightSegments(text, ranges)).toEqual([
      { text: "Find the ", matchIndex: null },
      { text: "refund", matchIndex: 4 },
      { text: ", then the ", matchIndex: null },
      { text: "Refund", matchIndex: 5 },
      { text: " total", matchIndex: null },
    ]);
  });

  it("handles matches at the very start and end", () => {
    const text = "abcXYZabc";
    const ranges: HighlightRange[] = [
      { start: 0, end: 3, index: 0 },
      { start: 6, end: 9, index: 1 },
    ];
    expect(highlightSegments(text, ranges)).toEqual([
      { text: "abc", matchIndex: 0 },
      { text: "XYZ", matchIndex: null },
      { text: "abc", matchIndex: 1 },
    ]);
  });

  it("round-trips the text for any ranges searchTurns can produce", () => {
    const text = "aaaa needle bb needle needle";
    const cases: HighlightRange[][] = [
      [],
      [{ start: 5, end: 11, index: 0 }],
      [
        { start: 5, end: 11, index: 0 },
        { start: 15, end: 21, index: 1 },
        { start: 22, end: 28, index: 2 },
      ],
      [{ start: 0, end: text.length, index: 7 }],
    ];
    for (const ranges of cases) {
      expect(join(text, ranges)).toBe(text);
    }
  });
});
