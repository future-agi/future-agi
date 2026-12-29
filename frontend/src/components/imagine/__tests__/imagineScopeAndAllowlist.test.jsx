import { beforeEach, describe, expect, it } from "vitest";
import { resolveBindings } from "../resolveBindings";
import { stripTraceContent } from "../consolidatePrompts";
import useImagineStore from "../useImagineStore";

const TRACE_DATA_B = {
  trace: { id: "trace-b", total_tokens: 420 },
  spans: [
    {
      id: "s-1",
      span_id: "s-1",
      name: "llm-call",
      observation_type: "llm",
      latency_ms: 120,
      total_tokens: 420,
      status: "ok",
    },
  ],
};

describe("Imagine view owner tokens, conversation scoping, and widget allowlists", () => {
  beforeEach(() => {
    useImagineStore.getState().reset();
  });

  it("gives each mounting drawer a fresh owner token and never inherits a released token", () => {
    const store = useImagineStore.getState();
    const tokenA = store.claimViewOwner("draft-1");
    store.releaseViewOwner("draft-1", tokenA);

    const tokenB = useImagineStore.getState().claimViewOwner("draft-1");
    expect(tokenB).not.toBe(tokenA);
    expect(useImagineStore.getState().viewOwners["draft-1"]?.token).toBe(
      tokenB,
    );
  });

  it("scopes conversation IDs per drawer and project", () => {
    const store = useImagineStore.getState();
    store.setConversationId("conv-p1-d1", "proj-1::draft-1::tok-1");
    store.setConversationId("conv-p2-d1", "proj-2::draft-1::tok-1");
    store.setConversationId("conv-p1-d2", "proj-1::draft-1::tok-2");

    const latest = useImagineStore.getState();
    expect(latest.getConversationId("proj-1::draft-1::tok-1")).toBe(
      "conv-p1-d1",
    );
    expect(latest.getConversationId("proj-2::draft-1::tok-1")).toBe(
      "conv-p2-d1",
    );
    expect(latest.getConversationId("proj-1::draft-1::tok-2")).toBe(
      "conv-p1-d2",
    );
    expect(latest.getConversationId("proj-3::draft-1::tok-1")).toBeNull();
  });

  it("strips metric_card trend/unbound subtitle and donut centerLabel on resolve and save", () => {
    const metricWidget = {
      id: "m-1",
      type: "metric_card",
      title: "Tokens",
      _source: { traceId: "trace-a", projectId: "proj-1" },
      config: {
        value: "999",
        subtitle: "Trace A bespoke note",
        trend: "+42% vs Trace A",
        trendDirection: "up",
        icon: "solar:bolt-linear",
        extraProse: "should not carry",
      },
      dataBinding: {
        valuePath: "trace.total_tokens",
        valueFormat: "{value} tok",
        secretNote: "strip from binding",
      },
    };

    const donutWidget = {
      id: "d-1",
      type: "donut_chart",
      title: "By Type",
      _source: { traceId: "trace-a", projectId: "proj-1" },
      config: {
        series: [10],
        labels: ["old"],
        centerLabel: "Trace A Total",
        colors: ["#111111"],
        extraField: "drop me",
      },
      dataBinding: {
        groupBy: "observation_type",
        aggregate: "count",
        unexpectedKey: "drop from binding",
      },
    };

    const [resolvedMetric, resolvedDonut] = resolveBindings(
      [metricWidget, donutWidget],
      TRACE_DATA_B,
      { traceId: "trace-b", projectId: "proj-1" },
    );

    expect(resolvedMetric.config.value).toBe("420 tok");
    expect(resolvedMetric.config.icon).toBe("solar:bolt-linear");
    expect(resolvedMetric.config.trendDirection).toBe("up");
    expect(resolvedMetric.config.trend).toBeUndefined();
    expect(resolvedMetric.config.subtitle).toBeUndefined();
    expect(resolvedMetric.config.extraProse).toBeUndefined();

    expect(resolvedDonut.config.labels).toEqual(["llm"]);
    expect(resolvedDonut.config.series).toEqual([1]);
    expect(resolvedDonut.config.colors).toEqual(["#111111"]);
    expect(resolvedDonut.config.centerLabel).toBeUndefined();
    expect(resolvedDonut.config.extraField).toBeUndefined();

    const [savedMetric, savedDonut] = stripTraceContent([
      metricWidget,
      donutWidget,
    ]);
    expect(savedMetric.config).toEqual({
      icon: "solar:bolt-linear",
      trendDirection: "up",
    });
    expect(savedMetric.dataBinding).toEqual({
      valuePath: "trace.total_tokens",
      valueFormat: "{value} tok",
    });
    expect(savedDonut.config).toEqual({ colors: ["#111111"] });
    expect(savedDonut.dataBinding).toEqual({
      groupBy: "observation_type",
      aggregate: "count",
    });
  });

  it("narrows live-trace widget config to renderer-allowlisted keys on resolve and save", () => {
    const liveWidgets = [
      {
        id: "st-1",
        type: "span_tree",
        _source: { traceId: "trace-a", projectId: "proj-1" },
        config: {
          showMetrics: false,
          visibleMetrics: { latency: true, tokens: false, cost: false },
          traceSummary: "Trace A secret summary",
        },
        dataBinding: { stray: true },
      },
      {
        id: "tl-1",
        type: "timeline",
        _source: { traceId: "trace-a", projectId: "proj-1" },
        config: { traceSummary: "Drop everything" },
      },
      {
        id: "ag-1",
        type: "agent_graph",
        _source: { traceId: "trace-a", projectId: "proj-1" },
        config: { direction: "LR", notes: "Drop me" },
      },
    ];

    const resolved = resolveBindings(liveWidgets, TRACE_DATA_B, {
      traceId: "trace-b",
      projectId: "proj-1",
    });
    expect(resolved[0].config).toEqual({
      showMetrics: false,
      visibleMetrics: { latency: true, tokens: false, cost: false },
    });
    expect(resolved[1].config).toEqual({});
    expect(resolved[2].config).toEqual({ direction: "LR" });

    const saved = stripTraceContent(liveWidgets);
    expect(saved[0].config).toEqual({
      showMetrics: false,
      visibleMetrics: { latency: true, tokens: false, cost: false },
    });
    expect(saved[0].dataBinding).toBeUndefined();
    expect(saved[1].config).toEqual({});
    expect(saved[2].config).toEqual({ direction: "LR" });
  });
});
