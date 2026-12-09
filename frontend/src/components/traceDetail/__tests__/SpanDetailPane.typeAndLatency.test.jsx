import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";

import SpanDetailPane from "../SpanDetailPane";
import TraceTreeV2 from "../TraceTreeV2";
import SpanTreeTimeline from "../SpanTreeTimeline";
import { resolveSpanKind } from "../spanTypeConfig";
import {
  getSpanLatencyColor,
  MIN_HIGHLIGHT_LATENCY_MS,
} from "../spanLatencyColor";

vi.mock("src/components/iconify", () => ({
  // Keep an icon class name so SpanTreeTimeline metric lookups match.
  // eslint-disable-next-line react/prop-types
  default: ({ icon }) => <span className="component-iconify" data-icon={icon} />,
}));

const theme = createTheme({ palette: palette("light") });

const toRgb = (color) => {
  const probe = document.createElement("span");
  probe.style.color = color;
  return probe.style.color;
};

const renderPane = (spanOverrides = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={{
          observation_span: {
            id: "span-root",
            trace: "trace-1",
            name: "traced_run",
            status: "OK",
            latency_ms: 80,
            start_time: "2026-10-14T11:08:13.000Z",
            ...spanOverrides,
          },
          children: [],
        }}
        projectId="project-1"
        onClose={vi.fn()}
        readOnly
      />
    </QueryClientProvider>,
    { theme },
  );

describe("SpanDetailPane root span type resolution", () => {
  it("omits the Type chip instead of printing Type : unknown when no FI span kind is present", () => {
    renderPane({ observation_type: "unknown" });

    expect(screen.queryByText(/Type\s*:/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Type : unknown")).not.toBeInTheDocument();
    expect(screen.getByText("Duration : 80ms")).toBeVisible();
  });

  it.each(["INTERNAL", "SERVER", "CLIENT", "PRODUCER", "CONSUMER"])(
    "omits the Type chip for an OTel %s-only span",
    (otelKind) => {
      renderPane({
        observation_type: "unknown",
        kind: otelKind,
        span_attributes: { "span.kind": otelKind },
      });

      expect(screen.queryByText(/Type\s*:/i)).not.toBeInTheDocument();
      expect(resolveSpanKind({ observation_type: otelKind })).toBeNull();
      expect(
        resolveSpanKind({
          kind: otelKind,
          span_attributes: { "span.kind": otelKind },
        }),
      ).toBeNull();
    },
  );

  it.each([
    [
      "gen_ai.span.kind attribute",
      {
        observation_type: "unknown",
        span_attributes: { "gen_ai.span.kind": "CHAIN" },
      },
      "Type : chain",
    ],
    [
      "fi.span.kind attribute",
      {
        observation_type: undefined,
        span_attributes: { "fi.span.kind": "AGENT" },
      },
      "Type : agent",
    ],
    [
      "span_kind alias",
      {
        observation_type: "unknown",
        span_kind: "TOOL",
      },
      "Type : tool",
    ],
  ])(
    "shows the FI span kind from %s instead of unknown",
    (_label, overrides, expectedChip) => {
      renderPane(overrides);
      expect(screen.getByText(expectedChip, { exact: true })).toBeVisible();
      expect(screen.queryByText("Type : unknown")).not.toBeInTheDocument();
    },
  );

  it("resolves known FI span kinds and returns null for unknown or non-FI values", () => {
    expect(resolveSpanKind({ observation_type: "llm" })).toBe("llm");
    expect(resolveSpanKind({ observation_type: "unknown" })).toBeNull();
    expect(resolveSpanKind({ observation_type: "INTERNAL" })).toBeNull();
    expect(resolveSpanKind({ span_kind: "custom_unlisted" })).toBeNull();
    expect(
      resolveSpanKind({
        observation_type: "unknown",
        span_attributes: { fi: { span: { kind: "RETRIEVER" } } },
      }),
    ).toBe("retriever");
    expect(
      resolveSpanKind({
        eval_attributes: JSON.stringify({ "openinference.span.kind": "TOOL" }),
      }),
    ).toBe("tool");
  });
});

describe("trace latency colour rule for fast child spans", () => {
  it("keeps 55 ms under an 80 ms root and 26 ms under a 30 ms root neutral", () => {
    expect(MIN_HIGHLIGHT_LATENCY_MS).toBe(500);
    expect(
      getSpanLatencyColor({
        latency: 55,
        rootLatency: 80,
        isRoot: false,
        hasError: false,
      }),
    ).toBe("text.disabled");
    expect(
      getSpanLatencyColor({
        latency: 26,
        rootLatency: 30,
        isRoot: false,
        hasError: false,
      }),
    ).toBe("text.disabled");
  });

  it("still flags a 900 ms child under a 1000 ms root as red and keeps root rules intact", () => {
    expect(
      getSpanLatencyColor({
        latency: 900,
        rootLatency: 1000,
        isRoot: false,
        hasError: false,
      }),
    ).toBe("accent.fail");
    expect(
      getSpanLatencyColor({
        latency: 600,
        rootLatency: 1000,
        isRoot: false,
        hasError: false,
      }),
    ).toBe("status.warning.fg");
    expect(
      getSpanLatencyColor({
        latency: 80,
        rootLatency: 80,
        isRoot: true,
        hasError: false,
      }),
    ).toBe("text.disabled");
    expect(
      getSpanLatencyColor({
        latency: 80,
        rootLatency: 80,
        isRoot: true,
        hasError: true,
      }),
    ).toBe("accent.fail");
  });

  it("renders fast 55 ms and 26 ms children neutrally and a 900 ms child red in TraceTreeV2 and SpanTreeTimeline", () => {
    const fastSpans = [
      {
        observation_span: {
          id: "root-fast",
          name: "traced_run",
          observation_type: "unknown",
          start_time: "2026-10-14T11:08:13.000Z",
          latency_ms: 80,
          status: "OK",
        },
        children: [
          {
            observation_span: {
              id: "child-55",
              name: "OpenAI Chat Completions",
              observation_type: "llm",
              parent_span_id: "root-fast",
              start_time: "2026-10-14T11:08:13.005Z",
              latency_ms: 55,
              status: "OK",
            },
            children: [],
          },
          {
            observation_span: {
              id: "child-26",
              name: "Fast helper",
              observation_type: "tool",
              parent_span_id: "root-fast",
              start_time: "2026-10-14T11:08:13.060Z",
              latency_ms: 26,
              status: "OK",
            },
            children: [],
          },
        ],
      },
    ];

    const slowSpans = [
      {
        observation_span: {
          id: "root-slow",
          name: "slow_run",
          observation_type: "chain",
          start_time: "2026-10-14T11:08:13.000Z",
          latency_ms: 1000,
          status: "OK",
        },
        children: [
          {
            observation_span: {
              id: "child-900",
              name: "Slow completion",
              observation_type: "llm",
              parent_span_id: "root-slow",
              start_time: "2026-10-14T11:08:13.050Z",
              latency_ms: 900,
              status: "OK",
            },
            children: [],
          },
        ],
      },
    ];

    const failRgb = toRgb(theme.palette.accent.fail);
    const warnRgb = toRgb(theme.palette.status.warning.fg);
    const neutralRgb = toRgb(theme.palette.text.disabled);

    const { rerender, unmount } = render(
      <TraceTreeV2 spans={fastSpans} onSelectSpan={vi.fn()} />,
      { theme },
    );
    for (const label of ["80ms", "55ms", "26ms"]) {
      const node = screen.getByText(label);
      expect(getComputedStyle(node).color).toBe(neutralRgb);
      expect(getComputedStyle(node).color).not.toBe(failRgb);
      expect(getComputedStyle(node).color).not.toBe(warnRgb);
    }

    rerender(<TraceTreeV2 spans={slowSpans} onSelectSpan={vi.fn()} />);
    expect(getComputedStyle(screen.getByText("900ms")).color).toBe(failRgb);
    unmount();

    const timeline = render(
      <SpanTreeTimeline
        spans={fastSpans}
        selectedSpanId={null}
        onSelectSpan={vi.fn()}
      />,
      { theme },
    );
    const metricEl = (label) =>
      screen
        .getAllByText(label)
        .find((node) => node.closest("span")?.querySelector("svg, [class*=icon]"))
        ?.closest("span");

    for (const label of ["55ms", "26ms"]) {
      const metric = metricEl(label);
      expect(metric).toBeTruthy();
      expect(getComputedStyle(metric).color).toBe(neutralRgb);
      expect(getComputedStyle(metric).color).not.toBe(failRgb);
      expect(getComputedStyle(metric).color).not.toBe(warnRgb);
    }

    timeline.rerender(
      <SpanTreeTimeline
        spans={slowSpans}
        selectedSpanId={null}
        onSelectSpan={vi.fn()}
      />,
    );
    expect(getComputedStyle(metricEl("900ms")).color).toBe(failRgb);
  });
});
