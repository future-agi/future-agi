import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ErrorAnalytics from "./ErrorAnalytics";

vi.mock("react-apexcharts", () => ({ default: () => <div /> }));
vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("./hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: () => ({
    isLoading: false,
    data: { breakdown: [], error_timeseries: [], top_errors: [] },
  }),
}));

it("labels the default group in sentence case", () => {
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <ErrorAnalytics
        start="2026-11-09T00:00:00.123Z"
        end="2026-11-10T00:00:00.123Z"
        granularity="hour"
      />
    </ThemeProvider>,
  );
  expect(screen.getByRole("button", { name: "Status code" })).toBeTruthy();
  expect(screen.queryByText("Status Code")).toBeNull();
});
