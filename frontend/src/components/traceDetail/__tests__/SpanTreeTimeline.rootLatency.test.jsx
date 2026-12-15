import { describe, it, expect, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { addIcon } from "@iconify/react";
import { render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import bundledIcons from "src/components/iconify/offline-icons.json";
import SpanTreeTimeline from "../SpanTreeTimeline";

addIcon("solar:clock-circle-linear", bundledIcons["solar:clock-circle-linear"]);

// regression item 12: the root span's latency is always 100% of the root
// latency, so the relative heat colour painted it red on every trace. Red is
// for errors only: an OK root shows a neutral latency, an errored root keeps
// the error colour.

const theme = createTheme({ palette: palette("light") });
const toRgb = (color) => {
  const probe = document.createElement("span");
  probe.style.color = color;
  return probe.style.color;
};
const FAIL = toRgb(theme.palette.accent.fail);
const NEUTRAL = toRgb(theme.palette.text.disabled);

const makeSpans = (rootStatus, childStatus = "OK") => [
  {
    observation_span: {
      id: "root",
      name: "root-agent",
      observation_type: "chain",
      start_time: "2026-03-29T10:00:00.000Z",
      latency_ms: 2000,
      status: rootStatus,
    },
    children: [
      {
        observation_span: {
          id: "child",
          name: "slow-child",
          observation_type: "llm",
          start_time: "2026-03-29T10:00:00.100Z",
          latency_ms: 1800,
          status: childStatus,
        },
        children: [],
      },
    ],
  },
];

// The metric row renders the latency next to a clock icon; the bar label is
// a separate plain text node. Pick the metric (the one with an svg sibling).
const latencyMetric = (label) => {
  const el = screen
    .getAllByText(label)
    .find((node) => node.closest("span")?.querySelector("svg, [class*=icon]"));
  expect(el).toBeTruthy();
  return el.closest("span");
};

const renderTimeline = (spans) =>
  render(
    <SpanTreeTimeline
      spans={spans}
      selectedSpanId={null}
      onSelectSpan={vi.fn()}
    />,
    { theme },
  );

describe("SpanTreeTimeline root latency colour", () => {
  it("shows the root latency in a neutral colour on an OK trace", () => {
    renderTimeline(makeSpans("OK"));
    const root = latencyMetric("2.0s");
    expect(getComputedStyle(root).color).not.toBe(FAIL);
    expect(getComputedStyle(root).color).toBe(NEUTRAL);
  });

  it("keeps the error colour on an errored root span", () => {
    renderTimeline(makeSpans("ERROR"));
    const root = latencyMetric("2.0s");
    expect(getComputedStyle(root).color).toBe(FAIL);
  });

  it("still flags a slow child span relative to the root", () => {
    renderTimeline(makeSpans("OK"));
    const child = latencyMetric("1.8s");
    expect(getComputedStyle(child).color).toBe(FAIL);
  });
});
