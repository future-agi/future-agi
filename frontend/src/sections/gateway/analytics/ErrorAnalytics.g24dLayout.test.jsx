import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ErrorAnalytics from "./ErrorAnalytics";

vi.mock("react-apexcharts", () => ({ default: () => <div /> }));
vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("./hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: () => ({
    isLoading: false,
    data: {
      total_errors: 12,
      total_requests: 100,
      breakdown: [
        {
          name: "429",
          error_count: 9,
          percentage_of_errors: 75,
          error_rate: 9,
          last_seen: "2026-11-23T12:18:00Z",
          sample_error_message: "Rate limit reached",
        },
      ],
      error_timeseries: [],
      top_errors: [],
    },
  }),
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}
beforeEach(() => setNarrow(true));
afterEach(() => {
  window.matchMedia = original;
});

const view = () =>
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

it("Top errors is a card per group on a phone, with every column and the link", () => {
  view();
  const list = screen.getByRole("list", { name: "Top errors" });
  const card = within(within(list).getAllByRole("listitem")[0]);
  expect(card.getByText("429")).toBeInTheDocument();
  expect(card.getByText(/Errors/)).toBeInTheDocument();
  expect(card.getByText(/Share/)).toBeInTheDocument();
  expect(card.getByText(/Error rate/)).toBeInTheDocument();
  expect(card.getByText(/Rate limit reached/)).toBeInTheDocument();
  expect(
    card.getByRole("link", { name: /View requests for 429/ }),
  ).toBeTruthy();
  expect(screen.queryByTestId("ag-grid")).toBeNull();
});

it("Top errors keeps the grid on a desktop", () => {
  setNarrow(false);
  view();
  expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
});
