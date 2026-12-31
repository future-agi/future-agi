import React from "react";
import { render, screen, fireEvent, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ErrorAnalytics from "../ErrorAnalytics";
import { parseAnalyticsQuery, serializeAnalyticsQuery } from "../queryState";

// Analytics > Errors can group by Category: who stopped the request (your
// budget, your gateway's rate limit, the provider, or a denied tool call).
// It asks the API for group_by=error_category (agentcc/services/analytics.py
// get_error_breakdown), names each bucket in words, and each bucket's "View
// requests" opens Logs filtered to that category.

const charts = vi.hoisted(() => ({ props: [], hook: null }));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props.push(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));
vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const BY_CATEGORY = [
  { name: "budget", error_count: 9 },
  { name: "rate_limit", error_count: 7 },
  { name: "provider", error_count: 5 },
  { name: "denied", error_count: 3 },
  { name: null, error_count: 1 },
];
const BY_STATUS = [{ name: "429", error_count: 25 }];

vi.mock("../hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: (args) => {
    charts.hook = args;
    return {
      isLoading: false,
      data: {
        breakdown: args.groupBy === "error_category" ? BY_CATEGORY : BY_STATUS,
        error_timeseries: [],
        top_errors: [],
      },
    };
  },
}));

const LIGHT = createTheme({ palette: palette("light"), typography });
const START = "2026-11-20T00:00:00Z";
const END = "2026-11-21T00:00:00Z";

const LABELS = {
  budget: "Budget limit",
  rate_limit: "Rate limited by your gateway",
  provider: "Provider error",
  denied: "Denied",
};

const renderErrors = (props = {}) =>
  render(
    <ThemeProvider theme={LIGHT}>
      <ErrorAnalytics start={START} end={END} granularity="hour" {...props} />
    </ThemeProvider>,
  );

const barCategories = () =>
  charts.props.filter((p) => p.type === "bar").at(-1).options.xaxis.categories;

describe("Errors grouped by Category", () => {
  it("offers only the groupings the API serves", () => {
    renderErrors();
    expect(charts.hook.groupBy).toBe("status_code");
    expect(
      within(screen.getByRole("group", { name: "Group by" }))
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual([
      "Status code",
      "Category",
      "Model",
      "Provider",
      "Billing mode",
      "Application",
      "Service",
    ]);
  });

  it("asks for group_by=error_category when Category is picked", () => {
    renderErrors();
    fireEvent.click(screen.getByRole("button", { name: "Category" }));
    expect(charts.hook.groupBy).toBe("error_category");
    expect(screen.getByRole("button", { name: "Category" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("reports a choice to a controlled owner", () => {
    const onGroupByChange = vi.fn();
    renderErrors({ groupBy: "status_code", onGroupByChange });
    fireEvent.click(screen.getByRole("button", { name: "Category" }));
    expect(onGroupByChange).toHaveBeenCalledWith("error_category");
  });

  it("names each bucket in words in the chart and the table", () => {
    charts.props = [];
    renderErrors({ groupBy: "error_category", onGroupByChange: vi.fn() });
    const categories = barCategories();
    Object.values(LABELS).forEach((label) => {
      expect(categories).toContain(label);
      expect(screen.getAllByText(label).length).toBeGreaterThan(0);
    });
    expect(categories).not.toContain("budget");
    expect(categories).not.toContain("rate_limit");
  });

  it("never reads the unrecorded bucket as a provider error", () => {
    charts.props = [];
    renderErrors({ groupBy: "error_category", onGroupByChange: vi.fn() });
    const categories = barCategories();
    expect(categories).toHaveLength(BY_CATEGORY.length);
    const unrecorded = categories[BY_CATEGORY.length - 1];
    expect(unrecorded).toBeTruthy();
    expect(unrecorded).not.toBe("Provider error");
    expect(Object.values(LABELS)).not.toContain(unrecorded);
  });

  it("opens Logs filtered to each bucket's category", () => {
    renderErrors({ groupBy: "error_category", onGroupByChange: vi.fn() });
    const hrefs = screen
      .getAllByRole("link", { name: /^View (requests|range) for/ })
      .map((link) => Object.fromEntries(new URL(link.href).searchParams));
    expect(hrefs).toHaveLength(BY_CATEGORY.length);
    const carried = hrefs
      .map((params) => params.error_category)
      .filter(Boolean)
      .sort();
    expect(carried).toEqual(["budget", "denied", "provider", "rate_limit"]);
    hrefs
      .filter((params) => params.error_category)
      .forEach((params) => {
        expect(params).toEqual({
          started_after: START,
          started_before: END,
          is_error: "true",
          error_category: params.error_category,
        });
      });
    expect(
      screen.getAllByRole("link", { name: /^View requests for/ }),
    ).toHaveLength(4);
  });
});

describe("a shared Analytics link", () => {
  it("round-trips the Errors Category grouping", () => {
    const now = new Date("2026-11-21T00:00:00Z");
    const state = parseAnalyticsQuery(
      "preset=7d&errors_group=error_category",
      now,
    );
    expect(state.groups.errors).toBe("error_category");
    expect(serializeAnalyticsQuery(state)).toContain(
      "errors_group=error_category",
    );
  });
});
