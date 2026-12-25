import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { BrowserRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { observePresetDateFilter } from "../../timeWindowPresets";
import ScoreAnalyticsView from "../ScoreAnalyticsView";
import { toApiWindow } from "../scoreAnalyticsCharts";

const hook = vi.hoisted(() => ({ calls: [], response: null }));
vi.mock("src/api/project/score-analytics", () => ({
  useScoreAnalytics: (projectId, params) => {
    hook.calls.push({ projectId, params });
    return hook.response;
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/imagine/widgets/WidgetBarChart", () => ({
  default: () => <div data-testid="bar-chart" />,
}));
vi.mock("src/components/imagine/widgets/WidgetLineChart", () => ({
  default: () => <div data-testid="line-chart" />,
}));
vi.mock("src/components/imagine/widgets/WidgetHeatmap", () => ({
  default: () => <div data-testid="heatmap-chart" />,
}));
vi.mock("src/sections/projects/DateTimeRangePicker", () => ({
  default: ({ setParentDateFilter, setDateOption }) => (
    <button
      type="button"
      onClick={() => {
        setDateOption("Custom");
        setParentDateFilter(["2026-10-01 00:00:00", "2026-10-08 00:00:00"]);
      }}
    >
      Pick range
    </button>
  ),
}));

const theme = createTheme({ palette: palette("light"), typography });

const LABELS = [
  { id: "a", name: "helpfulness", type: "numeric" },
  { id: "b", name: "accuracy", type: "numeric" },
];

const okResponse = {
  isLoading: false,
  isError: false,
  data: {
    labels: LABELS,
    window: { start: "x", end: "y" },
    distribution: {
      label: LABELS[0],
      kind: "numeric",
      n: 4,
      mean: 6.25,
      min: 2,
      max: 10,
      buckets: [{ lower: 0, upper: 10, count: 4 }],
      categories: [],
    },
    trend: [{ date: "2026-11-01", n: 4, mean: 6.25, ratios: [] }],
    agreement: null,
  },
};

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-search">{location.search}</div>;
}

const renderView = (route = "/dashboard/observe/p1/score-analytics") => {
  window.history.replaceState({}, "", route);
  return render(
    <ThemeProvider theme={theme}>
      <BrowserRouter>
        <Routes>
          <Route
            path="/dashboard/observe/:observeId/score-analytics"
            element={
              <>
                <ScoreAnalyticsView />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </BrowserRouter>
    </ThemeProvider>,
  );
};

const lastParams = () => hook.calls[hook.calls.length - 1].params;

beforeEach(() => {
  hook.calls = [];
  hook.response = okResponse;
});

afterEach(() => {
  window.history.replaceState({}, "", "/");
});

describe("ScoreAnalyticsView URL persistence", () => {
  it("restores source and custom date range from URL parameters", () => {
    const customRange = ["2026-10-01 00:00:00", "2026-10-08 00:00:00"];
    const encodedDate = encodeURIComponent(
      JSON.stringify({ dateFilter: customRange, dateOption: "Custom" }),
    );
    renderView(
      `/dashboard/observe/p1/score-analytics?score=a&source=api&scoreDateFilter=${encodedDate}`,
    );

    expect(lastParams().score_source).toBe("api");
    expect(screen.getByRole("combobox", { name: "Source" })).toHaveTextContent(
      "API",
    );
    const expectedWindow = toApiWindow(customRange);
    expect(lastParams().start_date).toBe(expectedWindow.start_date);
    expect(lastParams().end_date).toBe(expectedWindow.end_date);
  });

  it("re-resolves stale preset date ranges from URL parameters", () => {
    const stalePreset = encodeURIComponent(
      JSON.stringify({
        dateOption: "30D",
        dateFilter: ["2020-01-01 00:00:00", "2020-01-02 00:00:00"],
      }),
    );
    renderView(
      `/dashboard/observe/p1/score-analytics?score=a&scoreDateFilter=${stalePreset}`,
    );

    const freshWindow = toApiWindow(observePresetDateFilter("30D").dateFilter);
    expect(lastParams().start_date).toBe(freshWindow.start_date);
    expect(lastParams().end_date).toBe(freshWindow.end_date);
  });

  it("writes source and date range to URL and clears source on All sources", () => {
    renderView();

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Source" }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", { name: "API" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Pick range" }));

    const paramsAfterPick = new URLSearchParams(
      screen.getByTestId("location-search").textContent,
    );
    expect(paramsAfterPick.get("source")).toBe("api");
    expect(JSON.parse(paramsAfterPick.get("scoreDateFilter"))).toEqual({
      dateFilter: ["2026-10-01 00:00:00", "2026-10-08 00:00:00"],
      dateOption: "Custom",
    });

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Source" }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", {
        name: "All sources",
      }),
    );

    const paramsAfterClear = new URLSearchParams(
      screen.getByTestId("location-search").textContent,
    );
    expect(paramsAfterClear.has("source")).toBe(false);
  });
});
