import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ErrorAnalytics from "../ErrorAnalytics";

// Grouped by Category, the API names errors stored without a category
// "unknown". That bucket reads "No category" in the chart, the table and the
// link's name; other groupings keep their names as before.

const charts = vi.hoisted(() => ({ props: [], cards: false }));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props.push(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));
vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));
vi.mock("../../components/useCardLayout", () => ({
  default: () => charts.cards,
}));

const BY_CATEGORY = [
  { name: "budget", error_count: 9 },
  { name: "unknown", error_count: 4 },
  { name: "", error_count: 1 },
];
const BY_MODEL = [{ name: "unknown", error_count: 2 }];

vi.mock("../hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: (args) => ({
    isLoading: false,
    data: {
      breakdown: args.groupBy === "error_category" ? BY_CATEGORY : BY_MODEL,
      error_timeseries: [],
      top_errors: [],
    },
  }),
}));

const LIGHT = createTheme({ palette: palette("light"), typography });

const renderErrors = (groupBy) =>
  render(
    <ThemeProvider theme={LIGHT}>
      <ErrorAnalytics
        start="2026-11-20T00:00:00Z"
        end="2026-11-21T00:00:00Z"
        granularity="hour"
        groupBy={groupBy}
        onGroupByChange={vi.fn()}
      />
    </ThemeProvider>,
  );

const barCategories = () =>
  charts.props.filter((p) => p.type === "bar").at(-1).options.xaxis.categories;

describe("the API's unknown category bucket", () => {
  it("reads No category in the chart, the table and the link", () => {
    charts.props = [];
    charts.cards = false;
    renderErrors("error_category");
    expect(barCategories()).toEqual([
      "Budget limit",
      "No category",
      "No category",
    ]);
    expect(screen.queryByText("unknown")).not.toBeInTheDocument();
    expect(screen.getAllByText("No category").length).toBeGreaterThan(0);
    expect(
      screen.queryByRole("link", { name: /for unknown$/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.getAllByRole("link", { name: /for No category$/ }),
    ).toHaveLength(2);
  });

  it("reads No category on the narrow-screen cards", () => {
    charts.props = [];
    charts.cards = true;
    renderErrors("error_category");
    expect(screen.queryByText("unknown")).not.toBeInTheDocument();
    expect(screen.getAllByText("No category").length).toBeGreaterThan(0);
  });

  it("keeps the name unknown when grouped by something else", () => {
    charts.props = [];
    charts.cards = false;
    renderErrors("model");
    expect(barCategories()).toEqual(["unknown"]);
  });
});
