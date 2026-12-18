import { describe, expect, it } from "vitest";
import {
  LIVE_TRACE_TYPES,
  boundTraceKeys,
  isSameSource,
  showsInView,
} from "../widgetOrigin";
import { stripTraceContent } from "../consolidatePrompts";

const A1 = { traceId: "trace-a", projectId: "project-1" };
const B1 = { traceId: "trace-b", projectId: "project-1" };
const A2 = { traceId: "trace-a", projectId: "project-2" };

const stamp = (source) => (source ? { _source: source } : {});

const notes = (source) => ({
  id: "notes",
  type: "markdown",
  title: "Notes",
  config: { content: "Trace A has 3 errors." },
  ...stamp(source),
});

// A chart that reads its series from the spans of the trace on screen.
const chart = (source) => ({
  id: "latency",
  type: "bar_chart",
  title: "Latency by span",
  config: {
    series: [{ name: "Latency", data: [120] }],
    categories: ["root"],
  },
  dataBinding: {
    seriesFromSpans: { name: "Latency", valuePath: "latency_ms" },
    categoryPath: "name",
  },
  ...stamp(source),
});

// A chart Falcon gave its series outright, inside the binding.
const writtenChart = (source) => ({
  id: "errors",
  type: "bar_chart",
  title: "Errors by span",
  config: {},
  dataBinding: { series: [{ name: "errors", data: [3] }] },
  ...stamp(source),
});

const summary = (source) => ({
  id: "summary",
  type: "markdown",
  title: "Summary",
  config: { content: "Trace A has no errors." },
  dynamicAnalysis: { prompt: "Summarize this trace" },
  ...stamp(source),
});

// A span tree draws the spans of the trace on screen; its config is display
// options only.
const spanTree = (source) => ({
  id: "tree",
  type: "span_tree",
  title: "Span tree",
  config: { showMetrics: true },
  ...stamp(source),
});

const pie = (dataBinding) => ({ type: "pie_chart", dataBinding });
const table = (dataBinding) => ({ type: "data_table", dataBinding });
const metric = (dataBinding) => ({ type: "metric_card", dataBinding });

const unsaved = (origin) => ({ ...origin, saved: false });

describe("isSameSource", () => {
  it("needs the same trace in the same project", () => {
    expect(isSameSource(A1, A1)).toBe(true);
    expect(isSameSource(A1, B1)).toBe(false);
    expect(isSameSource(A1, A2)).toBe(false);
  });

  it("is never true without a trace and a project on both sides", () => {
    const noProject = { traceId: "trace-a" };
    expect(isSameSource(noProject, noProject)).toBe(false);
    expect(isSameSource(A1, noProject)).toBe(false);
    expect(isSameSource(undefined, A1)).toBe(false);
  });
});

describe("boundTraceKeys", () => {
  it("names the keys a binding fills from the trace on screen", () => {
    const byModel = pie({ groupBy: "model" });
    expect(boundTraceKeys(chart())).toEqual(["series", "categories"]);
    expect(boundTraceKeys(byModel)).toEqual(["series", "labels"]);
    expect(boundTraceKeys(table({ rowsFrom: "transcript" }))).toEqual(["rows"]);
  });

  it("names none for a binding that reads nothing from the trace", () => {
    const dynamicBound = { ...summary(), dataBinding: { valuePath: "x" } };
    expect(boundTraceKeys(writtenChart())).toEqual([]);
    expect(boundTraceKeys(pie({ aggregate: "count" }))).toEqual([]);
    expect(boundTraceKeys(notes())).toEqual([]);
    expect(boundTraceKeys(dynamicBound)).toEqual([]);
  });

  it("names a metric's subtitle only when the binding fills it", () => {
    const value = metric({ valuePath: "summary.totalSpans" });
    const both = metric({ valuePath: "x", subtitlePath: "trace.status" });
    expect(boundTraceKeys(value)).toEqual(["value"]);
    expect(boundTraceKeys(both)).toEqual(["value", "subtitle"]);
  });
});

describe("showsInView", () => {
  it("shows a static widget only on the trace and project it was written for", () => {
    expect(showsInView(notes(A1), unsaved(A1))).toBe(true);
    expect(showsInView(notes(A1), unsaved(B1))).toBe(false);
    expect(showsInView(notes(A1), unsaved(A2))).toBe(false);
  });

  it("shows a bound widget on any trace of its own project", () => {
    expect(showsInView(chart(A1), unsaved(B1))).toBe(true);
    expect(showsInView(chart(A1), unsaved(A2))).toBe(false);
  });

  it("shows a summary definition on any trace of its own project", () => {
    expect(showsInView(summary(A1), unsaved(B1))).toBe(true);
    expect(showsInView(summary(A1), unsaved(A2))).toBe(false);
  });

  it.each(LIVE_TRACE_TYPES)("shows a %s on its project's traces", (type) => {
    const widget = { ...spanTree(A1), type };
    expect(showsInView(widget, unsaved(B1))).toBe(true);
    expect(showsInView(widget, unsaved(A2))).toBe(false);
  });

  it("shows a chart given its data outright only on its own trace", () => {
    expect(showsInView(writtenChart(A1), unsaved(A1))).toBe(true);
    expect(showsInView(writtenChart(A1), unsaved(B1))).toBe(false);
  });

  it("shows nothing on a tab with no project", () => {
    const noProject = { traceId: "trace-a", saved: false };
    expect(showsInView(notes(A1), noProject)).toBe(false);
    expect(showsInView(chart(A1), noProject)).toBe(false);
    expect(showsInView(summary(A1), noProject)).toBe(false);
  });

  it("shows a widget with no stamp only as a saved view's own", () => {
    expect(showsInView(notes(), { ...A1, saved: true })).toBe(true);
    expect(showsInView(notes(), unsaved(A1))).toBe(false);
    expect(showsInView(chart(), unsaved(A1))).toBe(false);
  });
});

describe("stripTraceContent", () => {
  it("keeps a bound chart's binding and drops the trace data Falcon wrote", () => {
    const [saved] = stripTraceContent([chart(A1)]);

    expect(saved.dataBinding).toEqual(chart().dataBinding);
    expect(saved.config).toEqual({});
    expect(saved).not.toHaveProperty("_source");
  });

  it("drops a bound metric's unbound subtitle and keeps only allowlisted display keys", () => {
    const [saved] = stripTraceContent([
      {
        ...metric({ valuePath: "summary.totalSpans" }),
        config: {
          value: "12",
          subtitle: "Spans in this trace",
          icon: "solar:chart-linear",
        },
        _source: A1,
      },
    ]);

    expect(saved.config).toEqual({ icon: "solar:chart-linear" });
  });

  it("keeps a summary's prompt and drops what it said about the trace", () => {
    const [saved] = stripTraceContent([summary(A1)]);

    expect(saved.dynamicAnalysis).toEqual({ prompt: "Summarize this trace" });
    expect(saved.config).toEqual({});
    expect(saved).not.toHaveProperty("_source");
  });

  it("keeps a span tree's display options, without its stamp", () => {
    expect(stripTraceContent([spanTree(A1)])).toEqual([spanTree()]);
  });

  it("keeps a static widget as written, without its stamp", () => {
    expect(stripTraceContent([notes(A1)])).toEqual([notes()]);
    expect(stripTraceContent([writtenChart(A1)])).toEqual([writtenChart()]);
  });
});
