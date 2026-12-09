import { describe, it, expect, vi, beforeAll } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import TraceTreeV2 from "../TraceTreeV2";
import SpanTreeTimeline from "../SpanTreeTimeline";
import TraceDisplayPanel from "../TraceDisplayPanel";

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

const spans = [
  {
    observation_span: {
      id: "root",
      name: "root-agent",
      observation_type: "agent",
      start_time: "2026-03-29T10:00:00.000Z",
      latency_ms: 1000,
      status: "OK",
      span_events: [],
    },
    eval_scores: [],
    annotations: [],
    children: [
      {
        observation_span: {
          id: "rich",
          name: "rich-span",
          observation_type: "llm",
          start_time: "2026-03-29T10:00:00.100Z",
          latency_ms: 500,
          status: "OK",
          span_events: [{ name: "a" }, { name: "b" }, { name: "c" }],
        },
        eval_scores: [
          { eval_name: "accuracy", score: 30 },
          { eval_name: "relevance", score: 80 },
        ],
        annotations: [{ label_name: "quality", value: {} }],
        children: [],
      },
      {
        observation_span: {
          id: "bare",
          name: "bare-span",
          observation_type: "tool",
          start_time: "2026-03-29T10:00:00.700Z",
          latency_ms: 100,
          status: "OK",
        },
        children: [],
      },
    ],
  },
];

const OFF = { latency: false, tokens: false, cost: false };
const metric = (container, key) =>
  container.querySelector(`[data-span-metric="${key}"]`);

const VIEWS = [
  [
    "tree",
    (visibleMetrics) =>
      render(
        <TraceTreeV2
          spans={spans}
          selectedSpanId="root"
          onSelectSpan={vi.fn()}
          showMetrics
          visibleMetrics={visibleMetrics}
        />,
      ),
  ],
  [
    "timeline",
    (visibleMetrics) =>
      render(
        <SpanTreeTimeline
          spans={spans}
          selectedSpanId="root"
          onSelectSpan={vi.fn()}
          showMetrics
          visibleMetrics={visibleMetrics}
        />,
      ),
  ],
];

describe.each(VIEWS)("span metrics in the %s", (_name, mount) => {
  // Row order is root, rich, bare. `bare` has no annotations key and no
  // span_events key at all, which is "not loaded", never zero.
  const rows = (container, key) =>
    [
      ...container.querySelectorAll(
        "[data-span-metric], [data-span-metric-empty], [data-span-metric-unknown]",
      ),
    ]
      .filter((el) =>
        [
          el.dataset.spanMetric,
          el.dataset.spanMetricEmpty,
          el.dataset.spanMetricUnknown,
        ].includes(key),
      )
      .map((el) => [
        el.dataset.spanMetric !== undefined
          ? "count"
          : el.dataset.spanMetricEmpty !== undefined
            ? "empty"
            : "unknown",
        el.textContent.trim(),
        el.getAttribute("title"),
      ]);

  it("draws one exact evals badge per row", () => {
    const { container } = mount({ ...OFF, evals: true });
    expect(rows(container, "evals")).toEqual([
      ["empty", "0", "No evals"],
      ["count", "2", "2 evals"],
      ["empty", "0", "No evals"],
    ]);
  });

  it("draws 0 for an empty annotations array and an en dash when the key is absent", () => {
    const { container } = mount({ ...OFF, annotations: true });
    expect(rows(container, "annotations")).toEqual([
      ["empty", "0", "No annotations"],
      ["count", "1", "1 annotation"],
      ["unknown", "\u2013", "Annotations not loaded for this view"],
    ]);
  });

  it("draws 0 for an empty span_events array and an en dash when the key is absent", () => {
    const { container } = mount({ ...OFF, events: true });
    expect(rows(container, "events")).toEqual([
      ["empty", "0", "No events"],
      ["count", "3", "3 events"],
      ["unknown", "\u2013", "Events not loaded for this view"],
    ]);
  });

  it("draws nothing for a metric that is switched off", () => {
    const { container } = mount({ ...OFF, evals: true });
    expect(metric(container, "annotations")).toBeNull();
    expect(metric(container, "events")).toBeNull();
    expect(
      container.querySelector('[data-span-metric-empty="events"]'),
    ).toBeNull();
    expect(
      container.querySelector('[data-span-metric-unknown="events"]'),
    ).toBeNull();
  });
});

describe("display panel toggles", () => {
  it.each(["Evals", "Annotations", "Events"])(
    "%s toggle is enabled and reports its key",
    (label) => {
      const onToggleMetric = vi.fn();
      render(
        <TraceDisplayPanel
          anchorEl={document.body}
          open
          onClose={vi.fn()}
          viewMode="tree"
          onViewModeChange={vi.fn()}
          visibleMetrics={{ evals: false, annotations: false, events: false }}
          onToggleMetric={onToggleMetric}
          onToggleAgentGraph={vi.fn()}
          onResetView={vi.fn()}
        />,
      );
      const sw = screen.getByRole("checkbox", { name: label });
      expect(sw).not.toBeDisabled();
      expect(sw).not.toBeChecked();
      fireEvent.click(sw);
      expect(onToggleMetric).toHaveBeenCalledWith(label.toLowerCase());
    },
  );
});
