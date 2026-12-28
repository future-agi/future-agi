import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TrendsTab from "../TrendsTab";

// The windows and the no-data states are under test; the charts are stubs.
const state = vi.hoisted(() => ({ data: {}, calls: [] }));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedTrends: (clusterId, params) => {
    state.calls.push([clusterId, params]);
    return { data: state.data, isLoading: false };
  },
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));
// The browser zone differs from the API's, so titles must name the API's.
vi.mock("src/sections/common/format/fmt", async (importOriginal) => ({
  ...(await importOriginal()),
  viewerTimeZone: () => "America/Los_Angeles",
}));

const error = { cluster_id: "E-1" };
const payload = (overrides) => ({
  metrics: [],
  events_over_time: [],
  score_trends: [],
  activity_heatmap: [],
  time_zone: "Asia/Kolkata",
  ...overrides,
});

describe("TrendsTab windows", () => {
  beforeEach(() => {
    state.calls = [];
  });

  it("asks for the 14 day window the page is labelled with", () => {
    state.data = payload();

    render(<TrendsTab error={error} />);

    expect(state.calls[0]).toEqual([
      "E-1",
      { days: 14, tz: "America/Los_Angeles" },
    ]);
    expect(screen.getByText("Last 14 days")).toBeInTheDocument();
  });

  it("hides the delta of a metric with nothing to measure", () => {
    state.data = payload({
      metrics: [
        { label: "Avg eval score", value: "—", delta: 0, unit: "" },
        { label: "Error rate", value: "12%", delta: 3, unit: "%" },
      ],
    });

    render(<TrendsTab error={error} />);

    // Only the measured card keeps its "vs prev period" delta.
    expect(screen.getAllByText("vs prev period")).toHaveLength(1);
  });

  it("says the score chart has no scores in the window", () => {
    state.data = payload();

    render(<TrendsTab error={error} />);

    expect(
      screen.getByText("No eval scores in the last 14 days."),
    ).toBeInTheDocument();
  });

  it("labels the heatmap with its own 30 day window", () => {
    state.data = payload({
      activity_heatmap: [
        Array.from({ length: 24 }, (_, hour) => ({
          day: 0,
          hour,
          value: hour === 0 ? 2 : 0,
        })),
      ],
    });

    render(<TrendsTab error={error} />);

    expect(
      screen.getByText(
        "Activity Heatmap (errors by hour, last 30 days, Asia/Kolkata)",
      ),
    ).toBeInTheDocument();
  });

  it("names the API's time zone in the bucketed chart titles", () => {
    state.data = payload({
      activity_heatmap: [[{ day: 0, hour: 0, value: 1 }]],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("Score Trends (Asia/Kolkata)")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Activity Heatmap (errors by hour, last 30 days, Asia/Kolkata)",
      ),
    ).toBeInTheDocument();
  });

  it("hides vs prev when a score trend has only current-half scores", () => {
    state.data = payload({
      score_trends: [
        { label: "Faithfulness", current: 0.4, prev: null, sparkline: [0.4] },
      ],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("0.40")).toBeInTheDocument();
    expect(screen.queryByText("vs prev")).not.toBeInTheDocument();
  });

  it("renders em-dash and hides vs prev when current half has no scores", () => {
    state.data = payload({
      score_trends: [
        { label: "Faithfulness", current: null, prev: 0.7, sparkline: [0.7] },
      ],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("—")).toBeInTheDocument();
    expect(screen.queryByText("vs prev")).not.toBeInTheDocument();
  });

  it("shows vs prev delta when both halves have scores and renders 0.00 cleanly", () => {
    state.data = payload({
      score_trends: [
        {
          label: "Faithfulness",
          current: 0.8,
          prev: 0.5,
          sparkline: [0.5, 0.8],
        },
        { label: "Relevancy", current: 0, prev: null, sparkline: [0] },
      ],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("0.80")).toBeInTheDocument();
    expect(screen.getByText("+0.30")).toBeInTheDocument();
    expect(screen.getByText("0.00")).toBeInTheDocument();
    expect(screen.getAllByText("vs prev")).toHaveLength(1);
  });
});
