import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { BrowserRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { observePresetDateFilter } from "../../timeWindowPresets";
import ScoreAnalyticsView from "../ScoreAnalyticsView";
import { toApiWindow } from "../scoreBars";
import { overview, overviewRow, thumbsReport } from "./fixtures";

const hook = vi.hoisted(() => ({ calls: [], report: null, list: null }));
vi.mock("src/api/project/score-analytics", () => {
  const answer = (which) => (projectId, params, options) => {
    if (!options.enabled) return {};
    hook.calls.push({ projectId, params });
    return hook[which];
  };
  return {
    scoreAnalyticsKeys: { all: ["score-analytics"] },
    fetchNewestTraceId: vi.fn(),
    useNewestTraceId: vi.fn(),
    fetchScoreWritten: vi.fn(),
    useScoreWritten: () => ({}),
    useScoreWhere: () => ({}),
    useScoreAnalytics: answer("report"),
    useScoreOverview: answer("list"),
  };
});
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../LLMTracing/DateRangePill", () => ({
  default: ({ setDateFilter }) => (
    <button
      type="button"
      onClick={() =>
        setDateFilter({
          dateFilter: ["2026-10-01 00:00:00", "2026-10-08 00:00:00"],
          dateOption: "Custom",
        })
      }
    >
      Pick range
    </button>
  ),
}));

const theme = createTheme({ palette: palette("light"), typography });

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-search">{location.search}</div>;
}

const renderView = (route = "/dashboard/observe/p1/score-analytics") => {
  window.history.replaceState({}, "", route);
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <BrowserRouter>
          <Routes>
            <Route
              path="/dashboard/observe/:observeId/score-analytics"
              element={
                <HelmetProvider>
                  <ScoreAnalyticsView />
                  <LocationProbe />
                </HelmetProvider>
              }
            />
          </Routes>
        </BrowserRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

const lastParams = () => hook.calls.at(-1).params;

beforeEach(() => {
  hook.calls = [];
  hook.report = { isLoading: false, isError: false, data: thumbsReport() };
  hook.list = {
    isLoading: false,
    isError: false,
    data: overview([overviewRow("t")], {
      given_by: [
        { score_source: "api", annotator_id: null, name: null, n: 10 },
      ],
    }),
  };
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
      `/dashboard/observe/p1/score-analytics?score=t&source=api&scoreDateFilter=${encodedDate}`,
    );

    expect(lastParams().label_id).toBe("t");
    expect(lastParams().score_source).toBe("api");
    expect(
      screen.getByRole("combobox", { name: /^Given by/ }),
    ).toHaveTextContent("API");
    const expectedWindow = toApiWindow(customRange);
    expect(lastParams().start_date).toBe(expectedWindow.start_date);
    expect(lastParams().end_date).toBe(expectedWindow.end_date);
  });

  it("re-resolves stale preset date ranges from URL parameters", () => {
    const stalePreset = encodeURIComponent(
      JSON.stringify({
        dateOption: "7D",
        dateFilter: ["2020-01-01 00:00:00", "2020-01-02 00:00:00"],
      }),
    );
    renderView(
      `/dashboard/observe/p1/score-analytics?score=t&scoreDateFilter=${stalePreset}`,
    );

    const freshWindow = toApiWindow(observePresetDateFilter("7D"), "7D");
    expect(lastParams().start_date).toBe(freshWindow.start_date);
    expect(lastParams().end_date).toBe(freshWindow.end_date);
  });

  it("writes source and date range to URL and clears source on Everyone", () => {
    renderView();

    fireEvent.mouseDown(screen.getByRole("combobox", { name: /^Given by/ }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", { name: /^API/ }),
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

    fireEvent.mouseDown(screen.getByRole("combobox", { name: /^Given by/ }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", {
        name: "Everyone",
      }),
    );

    const paramsAfterClear = new URLSearchParams(
      screen.getByTestId("location-search").textContent,
    );
    expect(paramsAfterClear.has("source")).toBe(false);
  });
});
