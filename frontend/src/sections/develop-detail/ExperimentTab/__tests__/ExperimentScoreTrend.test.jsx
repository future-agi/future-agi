import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const chart = vi.hoisted(() => ({ props: null }));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chart.props = props;
    return <div data-testid="apex" />;
  },
}));
const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: http.get } };
});

import ExperimentScoreTrend from "../ExperimentScoreTrend";

const FIXTURE = {
  dataset_id: "d1",
  baseline_run_id: "r1",
  truncated: false,
  runs: [
    { run_id: "r1", label: "#1", name: "first", is_baseline: true },
    { run_id: "r2", label: "#2", name: "second", is_baseline: false },
    { run_id: "r3", label: "#3", name: null, is_baseline: false },
  ],
  evaluators: [
    {
      key: "m1",
      name: "Exact match",
      kind: "pass_rate",
      points: [
        { run_id: "r1", value: 0.25, n: 4 },
        { run_id: "r2", value: 0.5, n: 4 },
        { run_id: "r3", value: 0.75, n: 4 },
      ],
    },
    {
      key: "m2",
      name: "Tone",
      kind: "mean",
      points: [
        { run_id: "r2", value: 3.5, n: 4 },
        { run_id: "r3", value: 4, n: 4 },
      ],
    },
  ],
};

const renderTrend = (props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <ExperimentScoreTrend datasetId="d1" {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );

afterEach(() => {
  cleanup();
  chart.props = null;
  http.get.mockReset();
});

describe("ExperimentScoreTrend", () => {
  it("draws one line per evaluator with a point per run and marks the baseline", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: FIXTURE } });
    renderTrend();
    await screen.findByTestId("experiment-score-trend");
    expect(chart.props.series.map((s) => s.name)).toEqual([
      "Exact match",
      "Tone",
    ]);
    expect(chart.props.series[0].data).toEqual([0.25, 0.5, 0.75]);
    // Tone has no point on the first run: a gap, never a zero.
    expect(chart.props.series[1].data).toEqual([null, 3.5, 4]);
    expect(chart.props.options.xaxis.categories).toEqual(["#1", "#2", "#3"]);
    const [mark] = chart.props.options.annotations.xaxis;
    expect(mark.x).toBe("#1");
    expect(mark.label.text).toBe("Baseline");
  });

  it("names the run, the value and the row count in a point's tooltip", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: FIXTURE } });
    renderTrend();
    await screen.findByTestId("experiment-score-trend");
    const { formatter } = chart.props.options.tooltip.y;
    expect(formatter(0.5, { seriesIndex: 0, dataPointIndex: 1 })).toBe(
      "#2 second: 50.0% · 4 rows",
    );
    expect(formatter(3.5, { seriesIndex: 1, dataPointIndex: 1 })).toBe(
      "#2 second: 3.5 · 4 rows",
    );
  });

  it("opens the run of a clicked point", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: FIXTURE } });
    const onOpenRun = vi.fn();
    renderTrend({ onOpenRun });
    await screen.findByTestId("experiment-score-trend");
    chart.props.options.chart.events.markerClick({}, {}, { dataPointIndex: 2 });
    expect(onOpenRun).toHaveBeenCalledWith("r3");
  });

  it("shows nothing for fewer than two finished runs", async () => {
    http.get.mockResolvedValue({
      data: {
        status: true,
        result: { ...FIXTURE, runs: FIXTURE.runs.slice(0, 1) },
      },
    });
    renderTrend();
    await waitFor(() => expect(http.get).toHaveBeenCalled());
    expect(screen.queryByTestId("experiment-score-trend")).toBeNull();
  });
});
